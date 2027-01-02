"""
增强型资产选择器组件

基于左侧面板搜索功能设计，提供高性能的资产选择体验。
支持模糊搜索、数据库验证、多资产类型等特性。
"""

from loguru import logger
from typing import Dict, Any, List, Optional
from PyQt5.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLineEdit, QComboBox, 
    QPushButton, QLabel, QFrame, QApplication, QListWidget, 
    QListWidgetItem, QAbstractItemView, QMessageBox, QSizePolicy
)
from PyQt5.QtCore import QSize
from PyQt5.QtCore import Qt, QTimer, pyqtSignal, QThread, QObject, pyqtSlot
from PyQt5.QtGui import QFont, QPixmap, QIcon

from core.plugin_types import AssetType
from core.services.unified_data_manager import UnifiedDataManager
from core.services.asset_service import AssetService
from core.ui_asset_type_utils import UIAssetTypeUtils



def _resolve_asset_code(asset):
    """code/symbol 身份别名互核,返回 (代码或None, 是否冲突)。

    两别名都存在且不一致时拒绝该资产(不静默取首);空/'nan'/'None'/
    NaN 视为缺失;整数代码归一为字符串,浮点仅整数值可归一。
    """
    values = []
    for key in ('code', 'symbol'):
        try:
            value = asset.get(key)
        except Exception:
            value = None
        if value is None or isinstance(value, bool):
            continue
        if isinstance(value, float):
            if value != value or not value.is_integer():  # NaN/非整数
                continue
            value = str(int(value))
        elif isinstance(value, int):
            value = str(value)
        elif isinstance(value, str):
            value = value.strip()
        else:
            continue
        if value and value not in ('nan', 'None'):
            values.append(value)
    if not values:
        return None, False
    # 等价形式(600000/600000.SH)不误杀,市场冲突/占位词拒绝
    from core.symbol_identity import identity_conflict
    if identity_conflict(values):
        return None, True
    return values[0], False

class AssetSearchWorker(QObject):
    """资产搜索工作线程"""
    
    # 信号定义
    search_completed = pyqtSignal(object)  # (generation,search_text,asset_type,assets)
    error_occurred = pyqtSignal(str)     # 错误信号，传递错误信息
    
    def __init__(self, data_manager: UnifiedDataManager, asset_service: AssetService):
        super().__init__()
        self.data_manager = data_manager
        self.asset_service = asset_service
        self.is_searching = False
        self._request_gen = 0
        self._pending = None
        
    def search_assets(self, search_text: str, asset_type: AssetType) -> None:
        """异步搜索资产(忙时保留最新pending,旧结果代次作废)"""
        self._request_gen += 1
        _gen = self._request_gen
        if self.is_searching:
            self._pending = (_gen, search_text, asset_type)
            return

        self.is_searching = True
        logger.info(f"开始异步搜索资产: search_text={search_text}, asset_type={asset_type.value}")
        
        # 使用 QThreadPool 和 QRunnable 来处理线程操作
        from PyQt5.QtCore import QRunnable, QThreadPool
        
        class SearchTask(QRunnable):
            def __init__(self, search_function):
                super().__init__()
                self.search_function = search_function
                
            def run(self):
                self.search_function()
        
        def _search():
            try:
                assets = self._perform_search(search_text, asset_type)
                logger.info(f"搜索完成，获取到 {len(assets)} 个资产")
                
                # 使用 QTimer 在主线程中发射信号
                from PyQt5.QtCore import QCoreApplication
                QCoreApplication.postEvent(self, pyqtEvent(0, (_gen, search_text, asset_type.value, assets)))
            except Exception as e:
                logger.error(f"资产搜索失败: {e}")
                import traceback
                traceback.print_exc()
                QCoreApplication.postEvent(self, pyqtErrorEvent(0, str(e)))
            finally:
                self.is_searching = False
                if self._pending is not None:
                    _pg, _pt, _pa = self._pending; self._pending = None
                    # pending已是最新代次,直接续跑(不递增gen)
                    self._request_gen = _pg - 1
                    self.search_assets(_pt, _pa)
        
        # 自定义事件类，用于在主线程中处理搜索结果
        from PyQt5.QtCore import QEvent
        
        class pyqtEvent(QEvent):
            def __init__(self, type, data):
                super().__init__(QEvent.Type(QEvent.User + 1))
                self.data = data
        
        class pyqtErrorEvent(QEvent):
            def __init__(self, type, data):
                super().__init__(QEvent.Type(QEvent.User + 2))
                self.data = data
        
        # 重新实现event方法，处理自定义事件
        def event(self, event):
            if event.type() == QEvent.User + 1:
                # 处理搜索完成事件
                logger.info(f"收到搜索完成事件，资产数量: {len(event.data)}")
                self.search_completed.emit(event.data)
                return True
            elif event.type() == QEvent.User + 2:
                # 处理搜索错误事件
                self.error_occurred.emit(event.data)
                return True
            return super().event(event)
        
        # 动态替换event方法
        AssetSearchWorker.event = event
        
        # 执行搜索任务
        search_task = SearchTask(_search)
        QThreadPool.globalInstance().start(search_task)
        
    def _perform_search(self, search_text: str, asset_type: AssetType) -> List[Dict[str, Any]]:
        """执行资产搜索（修复版本）"""
        try:
            assets = []
            search_text = search_text.strip()
            
            # 1. 直接查询DuckDB数据库（参考左侧面板实现）
            try:
                import duckdb
                from pathlib import Path
                
                logger.info(f"直接查询DuckDB数据库: {asset_type.value}")
                
                # 获取数据库路径
                try:
                    from core.asset_database_manager import get_asset_separated_database_manager
                    asset_db_manager = get_asset_separated_database_manager()
                    db_path = asset_db_manager.get_database_path(asset_type)
                except Exception as e:
                    logger.warning(f"获取资产数据库路径失败: {e}，使用默认路径")
                    # 降级：使用默认路径
                    asset_type_str = asset_type.value.lower()
                    db_path = Path.cwd() / "cache" / "duckdb" / asset_type_str / f"{asset_type_str}_data.duckdb"
                    db_path = str(db_path)
                
                # 检查数据库文件是否存在
                if not Path(db_path).exists():
                    logger.warning(f"DuckDB文件不存在: {db_path}")
                else:
                    # 构建查询条件
                    query_conditions = ["asset_type = ?"]
                    _params = [asset_type.value]
                    if search_text:
                        query_conditions.append("(symbol LIKE ? ESCAPE '\\' OR name LIKE ? ESCAPE '\\')")
                        _esc=str(search_text).replace(chr(92),chr(92)*2).replace("%",chr(92)+"%").replace("_",chr(92)+"_"); _like=f"%{_esc}%"; _params += [_like, _like]
                    
                    # 构建查询SQL
                    base_query = "SELECT symbol as code, name, market, industry, sector, asset_type, updated_at as update_time FROM asset_metadata"
                    if query_conditions:
                        query = f"{base_query} WHERE {' AND '.join(query_conditions)}"
                    else:
                        query = base_query
                    
                    query += " ORDER BY symbol LIMIT 201"
                    
                    # 执行查询
                    with duckdb.connect(db_path) as conn:
                        # 检查表是否存在
                        table_check = "SHOW TABLES"
                        tables_result = conn.execute(table_check).fetchall()
                        table_names = [table[0] for table in tables_result]
                        
                        if 'asset_metadata' in table_names:
                            # 执行股票查询
                            asset_df = conn.execute(query, _params).df()
                            
                            if not asset_df.empty:
                                # 转换为标准格式
                                for _, row in asset_df.iterrows():
                                    code = str(row.get('code', ''))
                                    name = str(row.get('name', ''))
                                    
                                    if code and code != 'nan' and code != 'None':
                                        display_text = f"{code} {name}" if name and name != 'nan' and name != 'None' else code
                                        asset_item = {
                                            'code': code,
                                            'name': name if name != 'nan' and name != 'None' else '',
                                            'market': str(row.get('market', '')),
                                            'industry': str(row.get('industry', '')),
                                            'sector': str(row.get('sector', '')),
                                            'display': display_text
                                        }
                                        assets.append(asset_item)
                                
                                return assets
                            else:
                                logger.info("DuckDB查询返回空结果")
                
            except ImportError:
                logger.debug("duckdb模块不可用，跳过直接查询")
            except Exception as e:
                logger.warning(f"直接查询DuckDB失败: {e}")
            
            # 2. 优先使用AssetService（更稳定的API）
            if self.asset_service:
                try:
                    logger.info(f"使用AssetService搜索资产: {asset_type.value}")
                    asset_list = self.asset_service.get_asset_list(asset_type, market='all')
                    
                    if asset_list and isinstance(asset_list, list) and len(asset_list) > 0:
                        # 应用搜索过滤
                        if search_text:
                            search_lower = search_text.lower()
                            filtered_assets = [
                                asset for asset in asset_list
                                if search_lower in str(asset.get('code') or '').lower() or
                                   search_lower in str(asset.get('name') or '').lower() or
                                   search_lower in str(asset.get('symbol') or '').lower()
                            ]
                        else:
                            filtered_assets = asset_list
                        
                        # 标准化格式
                        standardized_assets = []
                        for asset in filtered_assets:
                            code, _conflict = _resolve_asset_code(asset)
                            if _conflict:
                                self.last_asset_identity_conflicts = getattr(
                                    self, 'last_asset_identity_conflicts', 0) + 1
                                logger.warning(
                                    f"资产身份冲突 code/symbol 不一致已拒绝: {asset!r}")
                                continue
                            name = str(asset.get('name', ''))

                            if code:
                                standardized_assets.append({
                                    'code': code,
                                    'name': name if name != 'nan' and name != 'None' else '',
                                    'market': str(asset.get('market', '')),
                                    'industry': str(asset.get('industry', '')),
                                    'sector': str(asset.get('sector', '')),
                                    'display': f"{code} {name}" if name and name != 'nan' and name != 'None' else code
                                })
                        
                        logger.info(f"AssetService搜索成功: {len(standardized_assets)} 个资产")
                        return standardized_assets
                        
                except Exception as e:
                    logger.warning(f"AssetService获取资产列表失败: {e}")
            
            # 3. 降级到UnifiedDataManager（修复参数格式）
            if self.data_manager:
                try:
                    
                    logger.info(f"使用UnifiedDataManager搜索资产: {asset_type}")
                    
                    # 转换资产类型为字符串，确保兼容性
                    asset_type_str = asset_type.value.lower()
                    asset_df = self.data_manager.get_asset_list(
                        asset_type=asset_type_str, 
                        market='all'
                    )
                    
                    if asset_df is not None and not asset_df.empty:
                        # 应用搜索过滤
                        if search_text:
                            search_lower = search_text.lower()
                            # 查找包含搜索文本的列
                            search_columns = ['code', 'symbol', 'name']
                            search_conditions = []
                            
                            for col in search_columns:
                                if col in asset_df.columns:
                                    search_conditions.append(
                                        asset_df[col].astype(str).str.contains(search_lower, case=False, na=False)
                                    )
                            
                            if search_conditions:
                                # 合并所有搜索条件
                                combined_condition = search_conditions[0]
                                for condition in search_conditions[1:]:
                                    combined_condition = combined_condition | condition
                                
                                filtered_df = asset_df[combined_condition]
                            else:
                                filtered_df = asset_df
                        else:
                            filtered_df = asset_df
                        
                        # 转换为标准格式
                        for _, row in filtered_df.iterrows():
                            code, _conflict = _resolve_asset_code(row)
                            if _conflict:
                                self.last_asset_identity_conflicts = getattr(
                                    self, 'last_asset_identity_conflicts', 0) + 1
                                logger.warning(
                                    "资产身份冲突 code/symbol 不一致已拒绝: "
                                    f"code={row.get('code')!r} symbol={row.get('symbol')!r}")
                                continue
                            name = str(row.get('name', ''))

                            if code:
                                assets.append({
                                    'code': code,
                                    'name': name if name != 'nan' and name != 'None' else '',
                                    'market': str(row.get('market', '')),
                                    'industry': str(row.get('industry', '')),
                                    'sector': str(row.get('sector', '')),
                                    'display': f"{code} {name}" if name and name != 'nan' and name != 'None' else code
                                })
                        
                        logger.info(f"UnifiedDataManager搜索成功: {len(assets)} 个资产")
                        return assets
                    else:
                        logger.warning("UnifiedDataManager返回空DataFrame")
                        
                except Exception as e:
                    logger.warning(f"UnifiedDataManager获取资产列表失败: {e}")
            
            # 无真实资产列表时返回空并明示，不再用硬编码资产冒充搜索结果
            logger.warning("资产搜索无真实数据返回空列表（硬编码回退已删除）")
            return []
            
        except Exception as e:
            logger.error(f"执行资产搜索失败: {e}")
            return []
    
    


class EnhancedAssetSelector(QWidget):
    """增强型资产选择器 widget(此前与 AssetSearchWorker 合并进同一类,
    __init__/_perform_search 互相覆盖,构造即无限递归)。"""

    asset_selected = pyqtSignal(object)

    def __init__(self, 
                 data_manager: Optional[UnifiedDataManager] = None,
                 asset_service: Optional[AssetService] = None,
                 default_asset_type: AssetType = AssetType.STOCK_A,
                 parent=None):
        """
        初始化增强型资产选择器
        
        Args:
            data_manager: 统一数据管理器
            asset_service: 资产服务
            default_asset_type: 默认资产类型
            parent: 父组件
        """
        super().__init__(parent)
        self.data_manager = data_manager
        self.asset_service = asset_service
        
        # 当前状态（支持多资产类型，默认股票A股）
        self.current_asset_type = default_asset_type
        self.current_search_text = ""
        self.search_timer = QTimer(self)
        self.search_timer.setSingleShot(True)
        self.search_timer.timeout.connect(self._perform_search)
        
        # 搜索工作线程
        self.search_worker = AssetSearchWorker(data_manager, asset_service)
        self.search_worker.search_completed.connect(self._on_search_completed)
        self.search_worker.error_occurred.connect(self._on_search_error)
        
        # 缓存
        self.asset_cache = {}  # 资产类型 -> 资产列表的缓存
        self.search_results = []  # 当前搜索结果
        
        # 初始化UI
        self._setup_ui()
        self._setup_connections()
        
        # 加载初始数据
        self._load_initial_assets()
    
    def _setup_ui(self) -> None:
        """设置用户界面（简化版：只支持股票A股）"""
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(5)
        
        # 设置大小策略，确保在QFormLayout中能正确显示
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setMinimumHeight(250)  # 设置最小高度
        
        # 标题区域（使用UIAssetTypeUtils动态获取显示名称）
        display_name = UIAssetTypeUtils.get_display_name(self.current_asset_type)
        title_label = QLabel(f"{display_name}选择")
        title_label.setStyleSheet("""
            QLabel {
                font-size: 12px;
                font-weight: bold;
                color: #2c3e50;
                padding: 5px 0px;
            }
        """)
        layout.addWidget(title_label)
        self.title_label = title_label  # 保存引用以便后续更新
        
        # 搜索区域
        search_frame = QFrame()
        search_layout = QHBoxLayout(search_frame)
        search_layout.setContentsMargins(0, 0, 0, 0)
        
        search_label = QLabel("搜索:")
        search_label.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        search_label.setMinimumWidth(40)
        search_label.setMaximumWidth(40)
        
        self.search_input = QLineEdit()
        asset_display_name = UIAssetTypeUtils.get_display_name(self.current_asset_type)
        self.search_input.setPlaceholderText(f"输入{asset_display_name}代码或名称（支持模糊匹配）...")
        self.search_input.setClearButtonEnabled(True)
        
        search_layout.addWidget(search_label)
        search_layout.addWidget(self.search_input)
        
        layout.addWidget(search_frame)
        
        # 搜索结果区域
        results_frame = QFrame()
        results_layout = QVBoxLayout(results_frame)
        results_layout.setContentsMargins(0, 0, 0, 0)
        
        # 搜索结果列表
        self.results_list = QListWidget()
        self.results_list.setMinimumHeight(150)  # 设置最小高度
        self.results_list.setMaximumHeight(300)  # 设置最大高度
        self.results_list.setAlternatingRowColors(True)
        self.results_list.setSelectionMode(QAbstractItemView.SingleSelection)
        self.results_list.itemClicked.connect(self._on_result_clicked)
        self.results_list.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        
        # 设置边框和样式，使其更明显
        self.results_list.setStyleSheet("""
            QListWidget {
                border: 1px solid #cccccc;
                border-radius: 3px;
                background-color: white;
            }
            QListWidget::item {
                padding: 5px;
            }
            QListWidget::item:selected {
                background-color: #e0e0e0;
            }
        """)
        
        results_layout.addWidget(QLabel(f"搜索结果 ({asset_display_name}):"))
        results_layout.addWidget(self.results_list, 1)  # 添加伸缩因子，确保列表框能自适应大小
        
        layout.addWidget(results_frame)
        
        # 已选择资产显示区域
        selected_frame = QFrame()
        selected_layout = QVBoxLayout(selected_frame)
        selected_layout.setContentsMargins(0, 0, 0, 0)
        
        selected_layout.addWidget(QLabel(f"已选择{asset_display_name}:"))
        
        self.selected_label = QLabel("未选择")
        self.selected_label.setStyleSheet("""
            QLabel {
                background-color: #24f0f0;
                border: 1px solid #cccccc;
                border-radius: 3px;
                padding: 5px;
                font-weight: bold;
                color: #34495e;
            }
        """)
        
        selected_layout.addWidget(self.selected_label)
        
        layout.addWidget(selected_frame)
    
    def _setup_connections(self) -> None:
        """设置信号连接"""
        # 搜索文本变化
        self.search_input.textChanged.connect(self._on_search_text_changed)
        
        # 回车键搜索
        self.search_input.returnPressed.connect(self._perform_search)
    
    def _load_initial_assets(self) -> None:
        """加载初始资产数据"""
        # 直接加载股票数据（不需要资产类型选择）
        self._load_assets_for_type(self.current_asset_type)
    

    
    def _load_assets_for_type(self, asset_type: AssetType) -> None:
        """为指定资产类型加载资产列表"""
        try:
            # 检查缓存
            cache_key = f"{asset_type.value}_all"
            _hit = self.asset_cache.get(cache_key)
            if _hit:
                import time as _t
                _ts,_assets = _hit if isinstance(_hit,tuple) else (0,_hit)
                from core.cache_freshness import is_fresh_ts as _fresh
                if _fresh(_ts, 300):
                    self._display_search_results(_assets); return
                self.asset_cache.pop(cache_key,None)
            
            # 异步加载资产列表
            self.search_worker.search_assets("", asset_type)
            
        except Exception as e:
            logger.error(f"加载资产类型 {asset_type.value} 失败: {e}")
    
    @pyqtSlot(str)
    def _on_search_text_changed(self, text: str) -> None:
        """处理搜索文本变化"""
        # 清除之前的定时器
        self.search_timer.stop()
        
        # 设置新的定时器（防抖）
        self.search_timer.start(300)  # 300ms延迟
    
    def _perform_search(self) -> None:
        """执行搜索"""
        try:
            search_text = self.search_input.text().strip()
            self.current_search_text = search_text
            
            # 如果搜索文本为空，显示所有资产
            if not search_text:
                self._load_assets_for_type(self.current_asset_type)
                return
            
            # 执行异步搜索
            self.search_worker.search_assets(search_text, self.current_asset_type)
            
        except Exception as e:
            logger.error(f"执行搜索失败: {e}")
    
    @pyqtSlot(object)
    def _on_search_completed(self, payload) -> None:
        """处理搜索完成(只认最新代次,按请求自带文本/类型入缓存)"""
        try:
            if isinstance(payload, tuple) and len(payload) == 4:
                _gen, _text, _type, assets = payload
                if _gen != getattr(self.search_worker, '_request_gen', _gen):
                    return  # 旧查询结果丢弃,不冒充新查询
            else:
                _text, _type, assets = self.current_search_text, self.current_asset_type.value, payload
            self.search_results = assets
            # 仅全量(_all)且非partial标记入缓存带TTL;搜索子集不冒充全量
            if assets and not _text and not getattr(assets,'_partial',False):
                import time as _t
                self.asset_cache[f"{_type}_all"] = (_t.time(), __import__('copy').deepcopy(assets))
            
            # 显示搜索结果
            logger.info(f"准备显示搜索结果，资产数量: {len(assets)}")
            self._display_search_results(assets)
            
            logger.info(f"搜索完成，找到 {len(assets)} 个资产")
            
        except Exception as e:
            logger.error(f"处理搜索结果失败: {e}")
            import traceback
            traceback.print_exc()
    
    @pyqtSlot(str)
    def _on_search_error(self, error_message: str) -> None:
        """处理搜索错误"""
        logger.error(f"搜索失败: {error_message}")
        QMessageBox.warning(self, "搜索错误", f"搜索资产失败: {error_message}")
    
    def _display_search_results(self, assets: List[Dict[str, Any]]) -> None:
        """显示搜索结果"""
        try:            
            # 清空列表
            self.results_list.clear()
            
            # 添加搜索结果
            for i, asset in enumerate(assets):
                item = QListWidgetItem(asset['display'])
                item.setData(Qt.UserRole, asset)  # 存储完整的资产数据
                self.results_list.addItem(item)
            
            # 如果没有结果，显示提示信息
            if not assets:
                logger.info("没有找到匹配的资产，显示提示信息")
                item = QListWidgetItem("没有找到匹配的资产")
                item.setFlags(Qt.NoItemFlags)
                item.setTextAlignment(Qt.AlignCenter)
                self.results_list.addItem(item)
            
            # 强制更新UI
            self.results_list.update()
            self.results_list.repaint()
            
            logger.info(f"显示搜索结果完成，当前列表项数量: {self.results_list.count()}")
            
        except Exception as e:
            logger.error(f"显示搜索结果失败: {e}")
            import traceback
            traceback.print_exc()
    
    @pyqtSlot(QListWidgetItem)
    def _on_result_clicked(self, item: QListWidgetItem) -> None:
        """处理搜索结果点击"""
        try:
            # 获取资产数据
            asset_data = item.data(Qt.UserRole)
            if not asset_data:
                return
            
            # 更新选择显示
            self.selected_label.setText(asset_data['display'])
            self.selected_label.setStyleSheet("""
                QLabel {
                    background-color: #e8f5e8;
                    border: 2px solid #4CAF50;
                    border-radius: 3px;
                    padding: 5px;
                    font-weight: bold;
                    color: #2E7D32;
                }
            """)
            
            # 发射选择信号
            self.asset_selected.emit(__import__('copy').deepcopy(asset_data))
            
            logger.info(f"已选择资产: {asset_data['display']}")
            
        except Exception as e:
            logger.error(f"处理资产选择失败: {e}")
    
    def get_selected_asset(self) -> Optional[Dict[str, Any]]:
        """获取当前选择的资产"""
        try:
            # 首先尝试从当前搜索结果中获取
            for asset in self.search_results:
                if asset['display'] == self.selected_label.text():
                    import copy as _c; return _c.deepcopy(asset)
            
            # 如果搜索结果中没有，尝试从缓存中获取
            cache_key = f"{self.current_asset_type.value}_all"
            if cache_key in self.asset_cache:
                for asset in (self.asset_cache[cache_key][1] if isinstance(self.asset_cache[cache_key],tuple) else self.asset_cache[cache_key]):
                    if asset['display'] == self.selected_label.text():
                        import copy as _c; return _c.deepcopy(asset)
            
            # 如果仍然没有找到，检查是否是默认的"未选择"状态
            if self.selected_label.text() == "未选择":
                return None
                
            return None
            
        except Exception as e:
            logger.error(f"获取选择资产失败: {e}")
            return None
    
    def set_selected_asset(self, asset_code: str) -> bool:
        """设置选中的资产"""
        try:
            # 在当前搜索结果中查找
            for asset in self.search_results:
                if asset['code'] == asset_code:
                    self.selected_label.setText(asset['display'])
                    self.asset_selected.emit(__import__('copy').deepcopy(asset))
                    return True
            
            # 如果当前搜索结果中没有，尝试从缓存中加载
            cache_key = f"{self.current_asset_type.value}_all"
            if cache_key in self.asset_cache:
                for asset in (self.asset_cache[cache_key][1] if isinstance(self.asset_cache[cache_key],tuple) else self.asset_cache[cache_key]):
                    if asset['code'] == asset_code:
                        self.selected_label.setText(asset['display'])
                        self.asset_selected.emit(__import__('copy').deepcopy(asset))
                        return True
            
            logger.warning(f"未找到资产代码: {asset_code}")
            return False
            
        except Exception as e:
            logger.error(f"设置选中资产失败: {e}")
            return False
    
    def clear_selection(self) -> None:
        """清空选择"""
        self.selected_label.setText("未选择")
        self.selected_label.setStyleSheet("""
            QLabel {
                background-color: #f0f0f0;
                border: 1px solid #cccccc;
                border-radius: 3px;
                padding: 5px;
                font-weight: bold;
            }
        """)
    
    def get_current_asset_type(self) -> AssetType:
        """获取当前资产类型"""
        return self.current_asset_type
    
    def sizeHint(self) -> QSize:
        """返回组件的建议大小"""
        # 确保在QFormLayout中能正确显示，设置合适的高度
        return QSize(400, 350)  # 宽度400，高度350，确保有足够空间显示搜索结果
    
    def minimumSizeHint(self) -> QSize:
        """返回组件的最小建议大小"""
        return QSize(300, 250)  # 最小宽度300，最小高度250