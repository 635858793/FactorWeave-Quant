#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
外部告警渠道配置持久化服务

提供外部告警渠道配置的保存、加载和管理功能
"""

import os
import json
from core.strict_json import strict_json_loads, strict_json_load_file

# iter220B: 告警渠道配置上限 1MiB(6 渠道配置远小于此,超限拒绝全量物化)
MAX_CONFIG_BYTES = 1024 * 1024
import threading
from typing import Dict, Any, Optional
from pathlib import Path
from loguru import logger


def _locked(fn):
    from functools import wraps
    @wraps(fn)
    def _w(self,*a,**k):
        with self._lock:
            return fn(self,*a,**k)
    return _w

class ExternalAlertConfigPersistence:
    """外部告警渠道配置持久化管理"""

    def __init__(self, config_dir: Optional[str] = None):
        """
        初始化配置持久化管理

        Args:
            config_dir: 配置目录路径，默认为项目config目录
        """
        if config_dir is None:
            # 默认配置目录
            project_root = Path(__file__).parent.parent.parent
            config_dir = project_root / 'config' / 'external_alerts'

        self.config_dir = Path(config_dir)
        self.config_dir.mkdir(parents=True, exist_ok=True)

        # 配置文件路径
        self.config_file = self.config_dir / 'channel_configs.json'
        self.backup_dir = self.config_dir / 'backups'
        self.backup_dir.mkdir(exist_ok=True)

        self.last_load_error = None
        self._lock = threading.RLock()
        self.last_load_degraded = False
        logger.info(f"外部告警渠道配置持久化初始化完成: {self.config_dir}")

    @_locked
    def save_channel_config(self, channel_type: str, config: Dict[str, Any]) -> bool:
        """
        保存单个渠道配置

        Args:
            channel_type: 渠道类型 (email, sms, webhook, dingtalk)
            config: 渠道配置

        Returns:
            是否保存成功
        """
        _valid = {'email', 'sms', 'webhook', 'dingtalk', 'desktop', 'sound'}
        if channel_type not in _valid or not isinstance(config, dict):
            logger.error(f"渠道类型/配置非法拒绝保存: {channel_type!r}")
            return False
        try:
            all_configs = self.load_all_configs()
            if self.last_load_error:
                logger.error("现有配置读取失败,拒绝覆盖保存防丢其它渠道")
                return False
            all_configs[channel_type] = config

            # 保存所有配置
            return self._save_all_configs(all_configs)

        except Exception as e:
            logger.error(f"保存渠道配置失败 [{channel_type}]: {e}")
            return False

    def load_channel_config(self, channel_type: str) -> Optional[Dict[str, Any]]:
        """
        加载单个渠道配置

        Args:
            channel_type: 渠道类型 (email, sms, webhook, dingtalk)

        Returns:
            渠道配置，如果不存在返回None
        """
        try:
            all_configs = self.load_all_configs()
            return all_configs.get(channel_type)

        except Exception as e:
            logger.error(f"加载渠道配置失败 [{channel_type}]: {e}")
            return None

    @_locked
    def save_all_configs(self, configs: Dict[str, Dict[str, Any]]) -> bool:
        """
        保存所有渠道配置

        Args:
            configs: 所有渠道配置字典

        Returns:
            是否保存成功
        """
        _valid = {'email', 'sms', 'webhook', 'dingtalk', 'desktop', 'sound'}
        if not isinstance(configs, dict) or not configs or any(
                k not in _valid or not isinstance(v, dict) for k, v in configs.items()):
            logger.error("save_all_configs非法(空/未知渠道/非dict)拒绝清空")
            return False
        try:
            # 创建备份
            self._create_backup()

            # 保存配置
            return self._save_all_configs(configs)

        except Exception as e:
            logger.error(f"保存所有渠道配置失败: {e}")
            return False

    @_locked
    def load_all_configs(self) -> Dict[str, Dict[str, Any]]:
        """
        加载所有渠道配置

        Returns:
            所有渠道配置字典
        """
        try:
            if not self.config_file.exists():
                self.last_load_error = None
                self.last_load_degraded = False
                return {}

            configs = strict_json_load_file(self.config_file, MAX_CONFIG_BYTES)
            if not isinstance(configs, dict):
                raise ValueError("配置格式错误:必须是字典")
            self.last_load_error = None
            self.last_load_degraded = False
            logger.debug(f"加载外部告警渠道配置成功: {list(configs.keys())}")
            return configs
        except (json.JSONDecodeError, ValueError) as e:
            logger.error(f"配置文件JSON格式错误: {e}")
            restored = self._restore_from_backup()
            if restored:
                # 留损坏副本后原子回写主文件并清error,解save恒拒死锁
                try:
                    from datetime import datetime as _dt
                    import shutil as _sh
                    _corrupt = self.backup_dir / f"corrupt_{_dt.now().strftime('%Y%m%d_%H%M%S_%f')}.json"
                    _sh.copy2(self.config_file, _corrupt)
                    os.chmod(_corrupt, 0o600)
                except Exception as _ce:
                    logger.warning(f"损坏配置副本保存失败: {_ce}")
                if self._save_all_configs(restored):
                    self.last_load_error = None
                    self.last_load_degraded = True  # 主文件曾损坏(含重复键),恢复后仍披露本次降级
                    logger.info("配置已从备份恢复并回写主文件")
                    return restored
                self.last_load_degraded = True
                self.last_load_error = 'restored_from_backup_degraded'
                return restored
            self.last_load_degraded = True
            self.last_load_error = str(e)
            return restored
        except Exception as e:
            logger.error(f"加载所有渠道配置失败: {e}")
            self.last_load_degraded = True
            self.last_load_error = str(e)
            return {}

    @_locked
    def delete_channel_config(self, channel_type: str) -> bool:
        """
        删除单个渠道配置

        Args:
            channel_type: 渠道类型 (email, sms, webhook, dingtalk)

        Returns:
            是否删除成功
        """
        try:
            all_configs = self.load_all_configs()
            if self.last_load_error:
                return False
            if channel_type not in all_configs:
                logger.warning(f"删除不存在的渠道配置: {channel_type}")
                return False
            del all_configs[channel_type]
            if not self._save_all_configs(all_configs):
                return False  # 保存失败不删备份
            for b in self.backup_dir.glob('channel_configs_*.json'):
                b.unlink(missing_ok=True)
            return True

        except Exception as e:
            logger.error(f"删除渠道配置失败 [{channel_type}]: {e}")
            return False

    def export_config(self, export_path: str) -> bool:
        """
        导出配置到指定路径

        Args:
            export_path: 导出文件路径

        Returns:
            是否导出成功
        """
        try:
            raw = self.load_all_configs()
            if self.last_load_error or not raw:
                logger.error("无可导出配置或读取失败")
                return False
            configs = self._redact(raw)
            with open(export_path, 'w', encoding='utf-8') as f:
                json.dump(configs, f, indent=2, ensure_ascii=False)
            os.chmod(export_path, 0o600)

            logger.info(f"配置导出成功: {export_path}")
            return True

        except Exception as e:
            logger.error(f"导出配置失败: {e}")
            return False

    @_locked
    def import_config(self, import_path: str) -> bool:
        """
        从指定路径导入配置

        Args:
            import_path: 导入文件路径

        Returns:
            是否导入成功
        """
        try:
            configs = strict_json_load_file(import_path, MAX_CONFIG_BYTES)

            if not isinstance(configs, dict) or not configs:
                raise ValueError("配置格式错误:必须是非空字典,拒绝清空全部配置")
            existing = self.load_all_configs()
            if self.last_load_error:
                return False
            # 脱敏占位***回导入保留现有真实凭据,不覆盖
            def _merge(new, old):
                if isinstance(new, dict):
                    return {k: _merge(v, (old or {}).get(k) if isinstance(old, dict) else None)
                            for k, v in new.items()}
                if new == '***' and old not in (None, '***'):
                    return old
                return new
            _valid = {'email', 'sms', 'webhook', 'dingtalk', 'desktop', 'sound'}
            _bad = [k for k in configs if k not in _valid or not isinstance(configs[k], dict)]
            if _bad:
                logger.error(f"导入配置含未知渠道类型,拒绝整包: {_bad}")
                return False
            # 合并语义:导入单渠道不抹掉其他已存渠道
            merged = {**existing, **{k: _merge(v, existing.get(k)) for k, v in configs.items()}}
            return self.save_all_configs(merged)

        except Exception as e:
            # 导入类拒绝(含重复键)不落盘,并披露 degraded
            logger.error(f"导入配置失败: {e}")
            self.last_load_degraded = True
            self.last_load_error = str(e)
            return False

    @staticmethod
    def _redact(obj):
        sensitive = ('password', 'passwd', 'pwd', 'smtp_pass', 'secret', 'api_key',
                     'apikey', 'x-api-key', 'access_key', 'signing_key', 'token',
                     'webhook_url', 'authorization', 'auth', 'bearer', 'headers',
                     'cookie', 'credential', 'private_key', 'signature', 'session')
        if isinstance(obj, dict):
            return {k: ('***' if any(s in str(k).lower() for s in sensitive) and v
                        else ExternalAlertConfigPersistence._redact(v))
                    for k, v in obj.items()}
        if isinstance(obj, list):
            return [ExternalAlertConfigPersistence._redact(x) for x in obj]
        if isinstance(obj, str):
            # 导出字符串值扫描URL query凭据/Bearer/userinfo明文
            import re as _re
            obj = _re.sub(r"([?&](?:token|access_token|api_key|apikey|password|passwd|pwd|secret|auth|signature|sign|key|session|credential)=)[^&#\s\"']+",
                          r'\g<1>***', obj, flags=_re.IGNORECASE)
            obj = _re.sub(r'(Bearer\s+)[A-Za-z0-9._~+/=-]+', r'\g<1>***', obj, flags=_re.IGNORECASE)
            obj = _re.sub(r"(://[^:/@\s\"']+:)[^/@\s\"']+(@)", r"\g<1>***\g<2>", obj)
            return obj
        return obj

    def _save_all_configs(self, configs: Dict[str, Dict[str, Any]]) -> bool:
        """
        保存所有配置到文件

        Args:
            configs: 配置字典

        Returns:
            是否保存成功
        """
        try:
            import tempfile
            fd, tmp = tempfile.mkstemp(dir=str(self.config_dir), prefix='.channel-', suffix='.tmp')
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as f:
                    json.dump(configs, f, indent=2, ensure_ascii=False)
                    f.flush(); os.fsync(f.fileno())
                os.chmod(tmp, 0o600)
                os.replace(tmp, self.config_file)
            except BaseException:
                try: os.unlink(tmp)
                except OSError: pass
                raise

            logger.debug(f"保存外部告警渠道配置成功: {list(configs.keys())}")
            return True

        except Exception as e:
            logger.error(f"保存配置文件失败: {e}")
            return False

    def _create_backup(self):
        """创建配置备份"""
        try:
            if not self.config_file.exists():
                return

            # 生成备份文件名（带时间戳）
            from datetime import datetime
            timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
            backup_file = self.backup_dir / f'channel_configs_{timestamp}.json'

            # 复制文件
            import shutil
            shutil.copy2(self.config_file, backup_file)

            logger.debug(f"创建配置备份: {backup_file}")

            # 清理旧备份（保留最近10个）
            self._cleanup_old_backups()

        except Exception as e:
            logger.warning(f"创建配置备份失败: {e}")

    def _cleanup_old_backups(self):
        """清理旧备份文件，保留最近10个"""
        try:
            backup_files = sorted(self.backup_dir.glob('channel_configs_*.json'), reverse=True)

            # 删除超过10个的备份
            for old_backup in backup_files[10:]:
                old_backup.unlink()
                logger.debug(f"删除旧备份: {old_backup}")

        except Exception as e:
            logger.warning(f"清理旧备份失败: {e}")

    def _restore_from_backup(self) -> Dict[str, Dict[str, Any]]:
        """
        从备份恢复配置

        Returns:
            恢复的配置字典
        """
        try:
            # 获取最新的备份文件
            backup_files = sorted(self.backup_dir.glob('channel_configs_*.json'), reverse=True)

            if not backup_files:
                logger.warning("没有可用的备份文件")
                return {}

            for _bf in backup_files:
                try:
                    configs = strict_json_load_file(_bf, MAX_CONFIG_BYTES)
                    if isinstance(configs, dict) and configs:
                        logger.info(f"从备份恢复配置: {_bf}")
                        return configs
                except Exception:
                    continue
            return {}

        except Exception as e:
            logger.error(f"从备份恢复配置失败: {e}")
            return {}

    def get_config_info(self) -> Dict[str, Any]:
        """
        获取配置信息

        Returns:
            配置信息字典
        """
        try:
            configs = self.load_all_configs()

            # 获取备份文件列表
            backup_files = list(self.backup_dir.glob('channel_configs_*.json'))
            backup_count = len(backup_files)

            # 获取配置文件修改时间
            config_mtime = None
            if self.config_file.exists():
                config_mtime = self.config_file.stat().st_mtime

            return {
                'config_file': str(self.config_file),
                'config_exists': self.config_file.exists(),
                'config_mtime': config_mtime,
                'backup_dir': str(self.backup_dir),
                'backup_count': backup_count,
                'configured_channels': list(configs.keys()),
                'channel_count': len(configs),
                'degraded': bool(self.last_load_degraded or self.last_load_error),
                'last_load_error': self.last_load_error,
            }

        except Exception as e:
            logger.error(f"获取配置信息失败: {e}")
            return {'degraded': True, 'last_load_error': str(e),
                    'configured_channels': [], 'channel_count': 0}


# 全局配置持久化实例
_persistence_instance: Optional[ExternalAlertConfigPersistence] = None


def get_alert_config_persistence() -> ExternalAlertConfigPersistence:
    """
    获取外部告警渠道配置持久化实例（单例）

    Returns:
        配置持久化实例
    """
    global _persistence_instance

    if _persistence_instance is None:
        _persistence_instance = ExternalAlertConfigPersistence()

    return _persistence_instance
