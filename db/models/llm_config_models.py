"""
LLM配置数据库模型

用于在数据库中存储和管理LLM配置
"""

import json
import os
from urllib.parse import urlparse
from datetime import datetime
from typing import Dict, Any, Optional, List
from pathlib import Path
from cryptography.fernet import Fernet
from loguru import logger
from core.database.unified_sqlite_access import UnifiedSQLiteAccess


REDACTED = "***REDACTED***"
_SECRET_KEYS = ("api_key", "api_secret", "secret", "password", "token",
                "access_key", "private_key", "authorization")
# 已知提供商官方域名 (与 llm_config_service 预设一致)
KNOWN_LLM_HOSTS = {
    "api.openai.com", "api.anthropic.com",
    "generativelanguage.googleapis.com", "dashscope.aliyuncs.com",
    "aip.baidubce.com", "open.bigmodel.cn", "api.deepseek.com",
    "api.baichuan-ai.com", "api.moonshot.cn",
}


def redact_config(obj):
    """递归脱敏: 密钥类字段一律占位符 (批次7: 历史表/导出明文)。"""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            lk = str(k).lower()
            # 精确/后缀匹配: max_tokens 含 token 子串不得误脱敏(iter221B)
            if any(lk == sk or lk.endswith('_' + sk)
                   for sk in _SECRET_KEYS) and v:
                out[k] = REDACTED
            else:
                out[k] = redact_config(v)
        return out
    if isinstance(obj, list):
        return [redact_config(v) for v in obj]
    return obj


def validate_base_url(base_url, allow_custom=False):
    """base_url 校验: 必须 https; 非已知官方域名须显式确认
    (allow_custom=True), 防 key 被发往任意端点。空值放行(用默认)。"""
    if not base_url:
        return True
    parsed = urlparse(str(base_url))
    if parsed.scheme != "https":
        raise ValueError(f"base_url 必须使用 https: {base_url!r}")
    host = (parsed.hostname or "").lower()
    if not host:
        raise ValueError(f"base_url 缺少主机名: {base_url!r}")
    if host not in KNOWN_LLM_HOSTS and not allow_custom:
        raise ValueError(
            f"base_url 域名 {host} 非已知提供商官方域名, "
            "如确为自建/兼容端点请显式 allow_custom_base_url=True 确认")
    return True


class LLMConfigManager:
    """LLM配置管理器"""

    def __init__(self, db_path: str = "data/factorweave_system.sqlite", key_path: Optional[str] = None):
        """
        初始化配置管理器

        Args:
            db_path: 数据库路径
            key_path: 加密密钥文件路径，如果为None则使用默认路径
        """
        self.db_path = db_path
        self._key_path = key_path
        self._init_database()
        self._init_encryption()

    def _init_database(self):
        """初始化数据库表"""
        try:
            db = UnifiedSQLiteAccess.get_instance(self.db_path)
            with db.get_connection() as conn:
                cursor = conn.cursor()

                # 创建LLM配置表
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS llm_config (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        provider TEXT UNIQUE NOT NULL,
                        api_key_encrypted TEXT NOT NULL,
                        api_secret_encrypted TEXT,
                        base_url TEXT,
                        model TEXT NOT NULL,
                        temperature REAL NOT NULL DEFAULT 0.7,
                        max_tokens INTEGER NOT NULL DEFAULT 2000,
                        timeout INTEGER NOT NULL DEFAULT 30,
                        enabled BOOLEAN DEFAULT 1,
                        proxy TEXT,
                        extra_params TEXT,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                """)

                # 创建LLM全局配置表
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS llm_global_config (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        config_key TEXT UNIQUE NOT NULL,
                        config_value TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                """)

                # 创建LLM配置历史表
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS llm_config_history (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        provider TEXT NOT NULL,
                        old_config TEXT,
                        new_config TEXT,
                        changed_by TEXT DEFAULT 'system',
                        changed_at TEXT NOT NULL,
                        operation TEXT NOT NULL
                    )
                """)
                logger.info("LLM配置数据库表初始化完成")

        except Exception as e:
            logger.error(f"初始化LLM配置数据库失败: {e}")
            logger.warning("🗄️ LLM配置数据库文件缺失或无法访问")
            logger.info("💡 系统将使用默认配置运行")
            logger.info("📁 数据库文件将在首次使用时自动创建")
            raise

    def _init_encryption(self):
        """初始化加密"""
        try:
            key_file = Path(self._key_path) if self._key_path else Path("config/.llm_key")
            
            if key_file.exists():
                # 收紧既有密钥文件权限 (旧版默认 umask 可达 0660)
                try:
                    os.chmod(key_file, 0o600)
                except OSError:
                    pass
                with open(key_file, 'rb') as f:
                    key = f.read()
            else:
                key = Fernet.generate_key()
                key_file.parent.mkdir(parents=True, exist_ok=True)
                fd = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, 'wb') as f:
                    f.write(key)
                logger.info("LLM加密密钥已生成")
            
            self.cipher = Fernet(key)
            logger.debug("LLM加密初始化成功")

        except Exception as e:
            logger.error(f"初始化LLM加密失败: {e}")
            raise

    def _safe_json_loads(self, json_str: Optional[str]) -> Any:
        """安全的JSON解析，处理空字符串和None"""
        if not json_str or not json_str.strip():
            return {}
        try:
            return json.loads(json_str)
        except json.JSONDecodeError as e:
            logger.warning(f"JSON解析失败: {e}, 使用空字典")
            return {}

    def _encrypt(self, data: str) -> str:
        """加密数据"""
        try:
            if not data:
                return ""
            encrypted = self.cipher.encrypt(data.encode('utf-8'))
            return encrypted.decode('utf-8')
        except Exception as e:
            logger.error(f"加密失败: {e}")
            raise

    def _decrypt(self, encrypted_data: str) -> str:
        """解密数据"""
        try:
            if not encrypted_data:
                return ""
            decrypted = self.cipher.decrypt(encrypted_data.encode('utf-8'))
            return decrypted.decode('utf-8')
        except Exception as e:
            logger.error(f"解密失败: {e}")
            raise

    def save_config(self, config: Dict[str, Any], changed_by: str = "user") -> bool:
        """
        保存LLM配置

        Args:
            config: 配置字典
            changed_by: 修改者

        Returns:
            是否成功
        """
        try:
            provider = config.get('provider')
            if not provider:
                raise ValueError("provider不能为空")
            _extra = config.get('extra_params') or {}
            validate_base_url(
                config.get('base_url'),
                allow_custom=__import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(config.get('allow_custom_base_url'))
                                  or (isinstance(_extra, dict)
                                      and __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(_extra.get('allow_custom_base_url'))))

            db = UnifiedSQLiteAccess.get_instance(self.db_path)
            with db.get_connection() as conn:
                cursor = conn.cursor()

                # 获取旧配置
                cursor.execute("SELECT * FROM llm_config WHERE provider = ?", (provider,))
                old_row = cursor.fetchone()

                current_time = datetime.now().isoformat()

                # 加密敏感信息; 脱敏占位/空值导入时保留既有密钥不覆盖
                _api_key = config.get('api_key', '')
                if (not _api_key or _api_key == REDACTED) and old_row:
                    api_key_encrypted = old_row[2]
                else:
                    api_key_encrypted = self._encrypt(
                        '' if _api_key == REDACTED else _api_key)
                _api_secret = config.get('api_secret', '')
                if (not _api_secret or _api_secret == REDACTED) and old_row:
                    api_secret_encrypted = old_row[3]
                else:
                    api_secret_encrypted = self._encrypt(_api_secret) \
                        if _api_secret and _api_secret != REDACTED else None

                # 序列化额外参数 - 确保空字典也被序列化
                extra_params = config.get('extra_params')
                if extra_params is None:
                    extra_params_json = None
                else:
                    extra_params_json = json.dumps(extra_params, ensure_ascii=False)

                if old_row:
                    # 记录历史
                    # 列序: id,provider,api_key_enc,api_secret_enc,
                    # base_url,model,temperature,max_tokens,timeout,
                    # enabled,proxy,extra_params (旧版下标整体错位,
                    # base_url 实际存的是加密 secret)
                    old_config = redact_config({
                        'provider': old_row[1],
                        'api_key': REDACTED if old_row[2] else '',
                        'base_url': old_row[4],
                        'model': old_row[5],
                        'temperature': old_row[6],
                        'max_tokens': old_row[7],
                        'timeout': old_row[8],
                        'enabled': bool(old_row[9]),
                        'proxy': old_row[10],
                        'extra_params': self._safe_json_loads(old_row[11])
                    })
                    cursor.execute("""
                        INSERT INTO llm_config_history (provider, old_config, new_config, changed_by, changed_at, operation)
                        VALUES (?, ?, ?, ?, ?, ?)
                    """, (provider, json.dumps(old_config, ensure_ascii=False), json.dumps(redact_config(config), ensure_ascii=False), changed_by, current_time, 'update'))

                    # 更新配置
                    cursor.execute("""
                        UPDATE llm_config 
                        SET api_key_encrypted = ?, api_secret_encrypted = ?, base_url = ?, model = ?,
                            temperature = ?, max_tokens = ?, timeout = ?, enabled = ?, proxy = ?, extra_params = ?, updated_at = ?
                        WHERE provider = ?
                    """, (
                        api_key_encrypted, api_secret_encrypted, config.get('base_url'), config.get('model'),
                        config.get('temperature', 0.7), config.get('max_tokens', 2000), config.get('timeout', 30),
                        1 if config.get('enabled', True) else 0, config.get('proxy'), extra_params_json, current_time, provider
                    ))
                else:
                    # 记录历史
                    cursor.execute("""
                        INSERT INTO llm_config_history (provider, old_config, new_config, changed_by, changed_at, operation)
                        VALUES (?, ?, ?, ?, ?, ?)
                    """, (provider, None, json.dumps(redact_config(config), ensure_ascii=False), changed_by, current_time, 'create'))

                    # 插入新配置
                    cursor.execute("""
                        INSERT INTO llm_config 
                        (provider, api_key_encrypted, api_secret_encrypted, base_url, model, temperature, max_tokens, timeout, enabled, proxy, extra_params, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (
                        provider, api_key_encrypted, api_secret_encrypted, config.get('base_url'), config.get('model'),
                        config.get('temperature', 0.7), config.get('max_tokens', 2000), config.get('timeout', 30),
                        1 if config.get('enabled', True) else 0, config.get('proxy'), extra_params_json, current_time, current_time
                    ))
                logger.info(f"LLM配置 {provider} 已保存")
                return True

        except Exception as e:
            logger.error(f"保存LLM配置失败: {e}", exc_info=True)
            raise  # 抛出异常而不是返回 False

    def get_config(self, provider: str) -> Optional[Dict[str, Any]]:
        """
        获取LLM配置

        Args:
            provider: 提供商名称

        Returns:
            配置字典，如果不存在返回None
        """
        try:
            db = UnifiedSQLiteAccess.get_instance(self.db_path)
            with db.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute("""
                    SELECT provider, api_key_encrypted, api_secret_encrypted, base_url, model, temperature, max_tokens, timeout, enabled, proxy, extra_params
                    FROM llm_config 
                    WHERE provider = ?
                """, (provider,))

                row = cursor.fetchone()
                if row:
                    return {
                        'provider': row[0],
                        'api_key': self._decrypt(row[1]),
                        'api_secret': self._decrypt(row[2]) if row[2] else None,
                        'base_url': row[3],
                        'model': row[4],
                        'temperature': row[5],
                        'max_tokens': row[6],
                        'timeout': row[7],
                        'enabled': bool(row[8]),
                        'proxy': row[9],
                        'extra_params': self._safe_json_loads(row[10])
                    }
                return None

        except Exception as e:
            logger.error(f"获取LLM配置失败: {e}")
            return None

    def get_all_configs(self) -> Dict[str, Dict[str, Any]]:
        """
        获取所有LLM配置

        Returns:
            配置字典
        """
        try:
            db = UnifiedSQLiteAccess.get_instance(self.db_path)
            with db.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute("""
                    SELECT provider, api_key_encrypted, api_secret_encrypted, base_url, model, temperature, max_tokens, timeout, enabled, proxy, extra_params
                    FROM llm_config
                """)

                configs = {}
                for row in cursor.fetchall():
                    provider = row[0]
                    configs[provider] = {
                        'provider': provider,
                        'api_key': self._decrypt(row[1]),
                        'api_secret': self._decrypt(row[2]) if row[2] else None,
                        'base_url': row[3],
                        'model': row[4],
                        'temperature': row[5],
                        'max_tokens': row[6],
                        'timeout': row[7],
                        'enabled': bool(row[8]),
                        'proxy': row[9],
                        'extra_params': self._safe_json_loads(row[10])
                    }

                return configs

        except Exception as e:
            logger.error(f"获取所有LLM配置失败: {e}")
            return {}

    def delete_config(self, provider: str, changed_by: str = "user") -> bool:
        """
        删除LLM配置

        Args:
            provider: 提供商名称
            changed_by: 修改者

        Returns:
            是否成功
        """
        try:
            db = UnifiedSQLiteAccess.get_instance(self.db_path)
            with db.get_connection() as conn:
                cursor = conn.cursor()

                # 获取旧配置
                cursor.execute("SELECT * FROM llm_config WHERE provider = ?", (provider,))
                old_row = cursor.fetchone()

                if old_row:
                    # 记录历史
                    # 列序: id,provider,api_key_enc,api_secret_enc,
                    # base_url,model,temperature,max_tokens,timeout,
                    # enabled,proxy,extra_params (旧版下标整体错位,
                    # base_url 实际存的是加密 secret)
                    old_config = redact_config({
                        'provider': old_row[1],
                        'api_key': REDACTED if old_row[2] else '',
                        'base_url': old_row[4],
                        'model': old_row[5],
                        'temperature': old_row[6],
                        'max_tokens': old_row[7],
                        'timeout': old_row[8],
                        'enabled': bool(old_row[9]),
                        'proxy': old_row[10],
                        'extra_params': self._safe_json_loads(old_row[11])
                    })
                    current_time = datetime.now().isoformat()
                    cursor.execute("""
                        INSERT INTO llm_config_history (provider, old_config, new_config, changed_by, changed_at, operation)
                        VALUES (?, ?, ?, ?, ?, ?)
                    """, (provider, json.dumps(old_config, ensure_ascii=False), None, changed_by, current_time, 'delete'))

                    # 删除配置
                    cursor.execute("DELETE FROM llm_config WHERE provider = ?", (provider,))
                    logger.info(f"LLM配置 {provider} 已删除")
                    return True
                else:
                    logger.warning(f"LLM配置 {provider} 不存在")
                    return False

        except Exception as e:
            logger.error(f"删除LLM配置失败: {e}")
            return False

    def get_config_history(self, provider: str = None, limit: int = 50) -> List[Dict[str, Any]]:
        """
        获取配置历史

        Args:
            provider: 提供商名称，None表示获取所有配置的历史
            limit: 限制返回数量

        Returns:
            历史记录列表
        """
        try:
            db = UnifiedSQLiteAccess.get_instance(self.db_path)
            with db.get_connection() as conn:
                cursor = conn.cursor()

                if provider:
                    cursor.execute("""
                        SELECT provider, old_config, new_config, changed_by, changed_at, operation
                        FROM llm_config_history 
                        WHERE provider = ?
                        ORDER BY changed_at DESC
                        LIMIT ?
                    """, (provider, limit))
                else:
                    cursor.execute("""
                        SELECT provider, old_config, new_config, changed_by, changed_at, operation
                        FROM llm_config_history 
                        ORDER BY changed_at DESC
                        LIMIT ?
                    """, (limit,))

                history = []
                for row in cursor.fetchall():
                    history.append({
                        'provider': row[0],
                        'old_config': self._safe_json_loads(row[1]) if row[1] else None,
                        'new_config': self._safe_json_loads(row[2]) if row[2] else None,
                        'changed_by': row[3],
                        'changed_at': row[4],
                        'operation': row[5]
                    })

                return history

        except Exception as e:
            logger.error(f"获取配置历史失败: {e}")
            return []

    def get_current_provider(self) -> Optional[str]:
        """
        获取当前提供商

        Returns:
            当前提供商名称，如果未设置返回None
        """
        try:
            db = UnifiedSQLiteAccess.get_instance(self.db_path)
            with db.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute("""
                    SELECT config_value FROM llm_global_config 
                    WHERE config_key = 'current_provider'
                """)

                row = cursor.fetchone()
                if row:
                    return row[0]
                return None

        except Exception as e:
            logger.error(f"获取当前提供商失败: {e}")
            return None

    def set_current_provider(self, provider: str) -> bool:
        """
        设置当前提供商

        Args:
            provider: 提供商名称

        Returns:
            是否成功
        """
        try:
            db = UnifiedSQLiteAccess.get_instance(self.db_path)
            with db.get_connection() as conn:
                cursor = conn.cursor()

                current_time = datetime.now().isoformat()

                # 检查是否存在
                cursor.execute("SELECT config_value FROM llm_global_config WHERE config_key = 'current_provider'")
                existing = cursor.fetchone()

                if existing:
                    # 更新
                    cursor.execute("""
                        UPDATE llm_global_config 
                        SET config_value = ?, updated_at = ?
                        WHERE config_key = 'current_provider'
                    """, (provider, current_time))
                else:
                    # 插入
                    cursor.execute("""
                        INSERT INTO llm_global_config (config_key, config_value, created_at, updated_at)
                        VALUES (?, ?, ?, ?)
                    """, ('current_provider', provider, current_time, current_time))
                logger.info(f"当前提供商已设置为 {provider}")
                return True

        except Exception as e:
            logger.error(f"设置当前提供商失败: {e}")
            return False

    def get_enabled_providers(self) -> List[str]:
        """
        获取已启用的提供商列表

        Returns:
            提供商名称列表
        """
        try:
            db = UnifiedSQLiteAccess.get_instance(self.db_path)
            with db.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute("""
                    SELECT provider FROM llm_config WHERE enabled = 1
                """)

                return [row[0] for row in cursor.fetchall()]

        except Exception as e:
            logger.error(f"获取已启用的提供商失败: {e}")
            return []

    def export_config(self, file_path: str,
                      include_secrets: bool = False) -> bool:
        """导出配置。默认脱敏 (批次7: 旧版明文导出全部 key);
        include_secrets=True 须显式 opt-in。文件权限 0600。"""
        try:
            configs = self.get_all_configs()
            if not include_secrets:
                configs = redact_config(configs)
            current_provider = self.get_current_provider()

            export_data = {
                'current_provider': current_provider,
                'providers': configs,
                'secrets_included': bool(include_secrets),
            }

            fd = os.open(file_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                json.dump(export_data, f, ensure_ascii=False, indent=2)
            try:
                os.chmod(file_path, 0o600)
            except OSError:
                pass
            
            logger.info(f"LLM配置已导出到: {file_path}")
            return True

        except Exception as e:
            logger.error(f"导出LLM配置失败: {e}")
            return False

    def import_config(self, file_path: str, changed_by: str = "import") -> bool:
        """
        从文件导入配置

        Args:
            file_path: 文件路径
            changed_by: 修改者

        Returns:
            是否成功
        """
        try:
            with open(file_path, 'r', encoding='utf-8') as f:
                import_data = json.load(f)

            providers = import_data.get('providers') if isinstance(import_data, dict) else None
            if not isinstance(providers, dict) or not providers:
                logger.error("LLM导入失败:无providers,拒绝零行报成功")
                return False
            failed = []
            for provider, config in providers.items():
                if not self.save_config(config, changed_by):
                    failed.append(provider)
            if failed:
                logger.error(f"LLM导入部分失败: {failed}")
                return False
            if import_data.get('current_provider'):
                if not self.set_current_provider(import_data['current_provider']):
                    logger.error("LLM导入:当前提供商设置失败")
                    return False
            logger.info(f"LLM配置已从 {file_path} 导入")
            return True

        except Exception as e:
            logger.error(f"导入LLM配置失败: {e}")
            return False


# 全局配置管理器实例
_config_manager = None

def get_llm_config_manager() -> LLMConfigManager:
    """获取全局LLM配置管理器实例"""
    global _config_manager
    if _config_manager is None:
        _config_manager = LLMConfigManager()
    return _config_manager
