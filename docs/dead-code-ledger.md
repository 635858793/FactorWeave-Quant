# 死代码分级清单（R4 生成 181 项：[A]137/[B]11/[C]33；2026-12-29 删除批+复活批已执行）

审计依据：功能价值审计逐项总表。分布：删除 113 / 复活接线 18 / 重写 17 / 保留 33。
复活执行（2026-12-29）：18 项中 8 项已接线真跑（feature_engineering、enhanced_circuit_breaker、
macro_economic_data_manager、model_converters、alert_rule_dialog、interval_stat_settings_dialog、
cache_status_monitor、intelligent_config_widget），1 项部分处理（enhanced_asset_selector 删硬编码
回退、暂无消费者未接入口），9 项登记未接（见下）。重写 17 项中 level2 已标注未接入并禁用臆造
端点，其余 16 项登记待重写。baostock 已补 SDK 依赖（.venv-r2 装 0.9.4），本机网络 login 超时未供数。
删除实证：113 文件已删，引用同步（gui 对话框注册表、quick_start、测试导入/源码断言、crypto_universal 摘 huobi）；插件扫描实测保留插件仍加载。
批次4 台账修正：huobi_plugin 已于 a8a77ce（恢复火币数据源插件）恢复，
下表 [已删] huobi 一行过期，现行状态为已恢复保留，删除计数相应为 112。

## 已删除（113）

- [已删] ai-model-general-scripts.generate_simple_models (ai-model-general-scripts/generate_simple_models.py)
- [已删] analysis.enhanced_stock_analyzer (analysis/enhanced_stock_analyzer.py)
- [已删] analysis.intelligent_signal_calculator (analysis/intelligent_signal_calculator.py)
- [已删] backtest.strategy_optimizer_new_top (backtest/strategy_optimizer_new_top.py)
- [已删] components.ai_assistant (components/ai_assistant.py)
- [已删] components.ai_report (components/ai_report.py)
- [已删] components.ai_strategy_generator (components/ai_strategy_generator.py)
- [已删] components.custom_indicator_manager (components/custom_indicator_manager.py)
- [已删] core.adapters.legacy_service_adapters (core/adapters/legacy_service_adapters.py)
- [已删] core.advanced_optimization.integration_test (core/advanced_optimization/integration_test.py)
- [已删] core.advanced_optimization.quick_test (core/advanced_optimization/quick_test.py)
- [已删] core.app_initialization (core/app_initialization.py)
- [已删] core.business.portfolio_manager (core/business/portfolio_manager.py)
- [已删] core.business.trading_manager (core/business/trading_manager.py)
- [已删] core.cache (core/cache/__init__.py)
- [已删] core.gui.widgets (core/gui/widgets/__init__.py)
- [已删] core.gui.widgets.performance (core/gui/widgets/performance/__init__.py)
- [已删] core.gui.widgets.performance.unified_performance_widget (core/gui/widgets/performance/unified_performance_widget.py)
- [已删] core.indicators.library.momentum (core/indicators/library/momentum.py)
- [已删] core.loguru_manager_simple (core/loguru_manager_simple.py)
- [已删] core.migration.asset_type_migration (core/migration/asset_type_migration.py)
- [已删] core.ml_scoring_engine (core/ml_scoring_engine.py)
- [已删] core.performance.enhanced_cache_system (core/performance/enhanced_cache_system.py)
- [已删] core.services.async_data_import_manager (core/services/async_data_import_manager.py)
- [已删] core.services.automated_remediation_service (core/services/automated_remediation_service.py)
- [已删] core.services.enhanced_async_plugin_discovery (core/services/enhanced_async_plugin_discovery.py)
- [已删] core.services.error_handling_service (core/services/error_handling_service.py)
- [已删] core.services.fallback_service (core/services/fallback_service.py)
- [已删] core.services.tet_framework_optimization (core/services/tet_framework_optimization.py)
- [已删] core.services.unified_data_accessor (core/services/unified_data_accessor.py)
- [已删] core.system_condition (core/system_condition.py)
- [已删] core.testing.performance_test_suite (core/testing/performance_test_suite.py)
- [已删] core.trading_system (core/trading_system.py)
- [已删] core.ui.panels.log_panel (core/ui/panels/log_panel.py)
- [已删] core.ui.panels.log_panel_loguru (core/ui/panels/log_panel_loguru.py)
- [已删] core.ui_integration.ui_models (core/ui_integration/ui_models.py)
- [已删] core.webgpu.error_handler (core/webgpu/error_handler.py)
- [已删] core.webgpu.error_recovery (core/webgpu/error_recovery.py)
- [已删] core.webgpu.memory_manager (core/webgpu/memory_manager.py)
- [已删] core.webgpu.performance_benchmarks (core/webgpu/performance_benchmarks.py)
- [已删] core.webgpu.pipeline_optimizer (core/webgpu/pipeline_optimizer.py)
- [已删] data.analyze_db (data/analyze_db.py)
- [已删] data.analyze_duckdb (data/analyze_duckdb.py)
- [已删] data.analyze_model_training (data/analyze_model_training.py)
- [已删] data.check_duckdb_path (data/check_duckdb_path.py)
- [已删] data.check_duckdb_usage (data/check_duckdb_usage.py)
- [已删] data.check_indexes (data/check_indexes.py)
- [已删] data.deep_analyze_db (data/deep_analyze_db.py)
- [已删] data.extract_summary (data/extract_summary.py)
- [已删] data.find_sqlite_lines (data/find_sqlite_lines.py)
- [已删] data.fix_text_to_integer (data/fix_text_to_integer.py)
- [已删] data.merge_strategy_signals (data/merge_strategy_signals.py)
- [已删] data.refactor_model_training (data/refactor_model_training.py)
- [已删] deployment.production_architecture_deployment (deployment/production_architecture_deployment.py)
- [已删] docs.memories.export_all_memories (docs/memories/export_all_memories.py)
- [已删] examples.indicator_system_demo (examples/indicator_system_demo.py)
- [已删] examples.system_maintenance_example (examples/system_maintenance_example.py)
- [已删] examples.system_optimizer_example (examples/system_optimizer_example.py)
- [已删] gui.adapters (gui/adapters/__init__.py)
- [已删] gui.adapters.unified_import_ui_adapter (gui/adapters/unified_import_ui_adapter.py)
- [已删] gui.coordinators (gui/coordinators/__init__.py)
- [已删] gui.coordinators.modern_ui_coordinator (gui/coordinators/modern_ui_coordinator.py)
- [已删] gui.dialogs._deprecated.advanced_data_export_dialog (gui/dialogs/_deprecated/advanced_data_export_dialog.py)
- [已删] gui.dialogs._deprecated.ai_strategy_management_dialog (gui/dialogs/_deprecated/ai_strategy_management_dialog.py)
- [已删] gui.dialogs._deprecated.data_export_dialog (gui/dialogs/_deprecated/data_export_dialog.py)
- [已删] gui.dialogs._deprecated.data_import_wizard_dialog (gui/dialogs/_deprecated/data_import_wizard_dialog.py)
- [已删] gui.dialogs._deprecated.data_management_dialog (gui/dialogs/_deprecated/data_management_dialog.py)
- [已删] gui.dialogs._deprecated.enhanced_plugin_manager_dialog (gui/dialogs/_deprecated/enhanced_plugin_manager_dialog.py)
- [已删] gui.dialogs._deprecated.enhanced_strategy_manager_dialog (gui/dialogs/_deprecated/enhanced_strategy_manager_dialog.py)
- [已删] gui.dialogs._deprecated.enhanced_strategy_manager_dialog_v3 (gui/dialogs/_deprecated/enhanced_strategy_manager_dialog_v3.py)
- [已删] gui.dialogs._deprecated.import_history_dialog (gui/dialogs/_deprecated/import_history_dialog.py)
- [已删] gui.dialogs._deprecated.plugin_manager_dialog (gui/dialogs/_deprecated/plugin_manager_dialog.py)
- [已删] gui.dialogs.adaptive_pool_config_dialog (gui/dialogs/adaptive_pool_config_dialog.py)
- [已删] gui.dialogs.optimized_duckdb_import_dialog (gui/dialogs/optimized_duckdb_import_dialog.py)
- [已删] gui.dialogs.quality_report_dialog (gui/dialogs/quality_report_dialog.py)
- [已删] gui.feedback (gui/feedback/__init__.py)
- [已删] gui.feedback.interaction_feedback_system (gui/feedback/interaction_feedback_system.py)
- [已删] gui.personalization (gui/personalization/__init__.py)
- [已删] gui.personalization.user_preferences_manager (gui/personalization/user_preferences_manager.py)
- [已删] gui.registry (gui/registry/__init__.py)
- [已删] gui.registry.component_registry (gui/registry/component_registry.py)
- [已删] gui.widgets.adaptive_pool_config_widget (gui/widgets/adaptive_pool_config_widget.py)
- [已删] gui.widgets.ai_prediction_display (gui/widgets/ai_prediction_display.py)
- [已删] gui.widgets.anomaly_detection_display (gui/widgets/anomaly_detection_display.py)
- [已删] gui.widgets.config_recommendation_panel (gui/widgets/config_recommendation_panel.py)
- [已删] gui.widgets.context_menu_manager (gui/widgets/context_menu_manager.py)
- [已删] gui.widgets.data_import_widget_enhancements (gui/widgets/data_import_widget_enhancements.py)
- [已删] gui.widgets.enhanced_data_import_features (gui/widgets/enhanced_data_import_features.py)
- [已删] gui.widgets.enhanced_performance_dashboard (gui/widgets/enhanced_performance_dashboard.py)
- [已删] gui.widgets.performance.components.metric_card_temp (gui/widgets/performance/components/metric_card_temp.py)
- [已删] models.model_training (models/model_training.py)
- [已删] optimization.architecture_performance_optimizer (optimization/architecture_performance_optimizer.py)
- [已删] optimization.async_data_processor (optimization/async_data_processor.py)
- [已删] optimization.final_architecture_optimization (optimization/final_architecture_optimization.py)
- [已恢复 a8a77ce] plugins.data_sources.crypto.huobi_plugin (plugins/data_sources/crypto/huobi_plugin.py) — 曾删后恢复, 现行保留
- [已删] plugins.indicators.my_custom_indicator.indicator_impl (plugins/indicators/my_custom_indicator/indicator_impl.py)
- [已删] plugins.indicators.my_custom_indicator.indicators (plugins/indicators/my_custom_indicator/indicators.py)
- [已删] plugins.sentiment_data_sources.config_base_loguru (plugins/sentiment_data_sources/config_base_loguru.py)
- [已删] strategies.adaptive_strategy (strategies/adaptive_strategy.py)
- [已删] strategies.strategy_adapters (strategies/strategy_adapters.py)
- [已删] tools._fix_main_window_remaining (tools/_fix_main_window_remaining.py)
- [已删] tools._fix_risk_agent_syntax (tools/_fix_risk_agent_syntax.py)
- [已删] tools._fix_sentiment_agent (tools/_fix_sentiment_agent.py)
- [已删] tools._fix_syntax_batch (tools/_fix_syntax_batch.py)
- [已删] tools._fix_syntax_errors (tools/_fix_syntax_errors.py)
- [已删] tools.add_missing_table_types (tools/add_missing_table_types.py)
- [已删] tools.legacy_cleanup_tool (tools/legacy_cleanup_tool.py)
- [已删] tools.legacy_to_plugin_converter (tools/legacy_to_plugin_converter.py)
- [已删] tools.simple_schema_check (tools/simple_schema_check.py)
- [已删] utils.cache (utils/cache.py)
- [已删] utils.data_sync (utils/data_sync.py)
- [已删] utils.ui_components (utils/ui_components.py)
- [已删] utils.ui_optimizer (utils/ui_optimizer.py)

## 复活接线（18）：已接线 8 / 部分处理 1 / 登记未接 9

- [登记未接] components.ai_multimodal (components/ai_multimodal.py) — 需付费 OpenAI key，未配置不接
- [已复活] core.data.model_converters (core/data/model_converters.py) — 宏观记录校验接线，修未知字段整批丢弃
- [登记未接] core.network.akshare_network_config (core/network/akshare_network_config.py) — 代理池无现行消费者，待 akshare 限流实测再接
- [已复活] core.risk.enhanced_circuit_breaker (core/risk/enhanced_circuit_breaker.py) — 分类熔断接数据源路由
- [登记未接] core.services.database_monitoring_service (core/services/database_monitoring_service.py) — 无连接池指标消费者
- [已复活] core.services.feature_engineering (core/services/feature_engineering.py) — 统一特征库，两处内嵌改调用，因果截断测试
- [登记未接] core.services.integrated_signal_aggregator_service (core/services/integrated_signal_aggregator_service.py) — 与 GUI 版聚合重叠，先定唯一入口再接
- [已复活] core.services.macro_economic_data_manager (core/services/macro_economic_data_manager.py) — AkShare 宏观源+PIT 发布日过滤+vintage 修订
- [已接本地基线 批次4] core.services.performance_baseline_service — compare_with_local_baseline_file 接 core/performance_baseline_compare.py 本地 JSON 基线比对 (CI exit code), 服务本体仍无生产消费者
- [登记未接] core.services.progress_persistence_manager (core/services/progress_persistence_manager.py) — 下载断点已有，通用检查点无消费者
- [部分处理] gui.components.enhanced_asset_selector (gui/components/enhanced_asset_selector.py) — 硬编码资产回退已删，暂无消费者未接入口
- [已复活] gui.dialogs.alert_rule_dialog (gui/dialogs/alert_rule_dialog.py) — 工具菜单入口+dict 适配落库+引擎热加载
- [已复活] gui.dialogs.interval_stat_settings_dialog (gui/dialogs/interval_stat_settings_dialog.py) — 阈值接区间统计判定+菜单入口
- [已复活] gui.widgets.cache_status_monitor (gui/widgets/cache_status_monitor.py) — 菜单入口+CacheService 真实指标，修仪表递归崩溃
- [已复活] gui.widgets.intelligent_config_widget (gui/widgets/intelligent_config_widget.py) — 工具菜单入口
- [登记未接] utils.formatting_utils (utils/formatting_utils.py) — 与散落格式化实现重复，解耦去重后再接
- [登记未接] utils.pattern_utils (utils/pattern_utils.py) — 同上
- [登记未接] utils.trading_utils (utils/trading_utils.py) — 重型导入>20s，先解耦再接

## 重写待办（17）：level2 已标注未接入，其余 16 登记待重写（假数据/泄漏/端点臆造等）

- [禁用入口 批次4] ai-model-general-scripts.generate_ai_models — 随机数据冒充训练, 默认拒绝运行, --allow-synthetic-demo 才演示且产物 synthetic 标记
- [保留] components.ai_alert (components/ai_alert.py)
- [保留] components.ai_kg (components/ai_kg.py)
- [保留] components.ai_market_news (components/ai_market_news.py)
- [保留] components.ai_rebalance (components/ai_rebalance.py)
- [保留] components.market_sentiment (components/market_sentiment.py)
- [保留] core.services.auto_ml_optimizer (core/services/auto_ml_optimizer.py)
- [已加固 批次4] core.services.auto_training_pipeline — auto_deploy 默认关, 裸 pickle 部署须显式 opt-in 否则 fail-closed
- [保留] core.services.indicator_dependency_manager (core/services/indicator_dependency_manager.py)
- [禁用入口 批次4] db.master_init — 自称唯一入口实际跑不起来, 默认拒绝并指向真实初始化路径, 文件保留待重写
- [保留] deployment.scripts.start_production (deployment/scripts/start_production.py)
- [保留] gui.dialogs.distributed_service_monitor_dialog (gui/dialogs/distributed_service_monitor_dialog.py)
- [保留] gui.dialogs.enhanced_config_management_dialog (gui/dialogs/enhanced_config_management_dialog.py)
- [保留] gui.dialogs.indicator_selection_dialog (gui/dialogs/indicator_selection_dialog.py)
- [保留] gui.widgets.universal_network_config_widget (gui/widgets/universal_network_config_widget.py)
- [保留] plugins.data_sources.futures.wenhua_plugin (plugins/data_sources/futures/wenhua_plugin.py)
- [标注未接入] plugins.data_sources.stock.level2_realtime_plugin (plugins/data_sources/stock/level2_realtime_plugin.py) — 端点臆造默认禁用，UI/代码明示未接入，待真实 Level-2 源

## 保留（33）
真插件启动扫描加载 / CI·文档·验收工具 / 占位父包 / 保留观察（database_admin、tdx_server_manager），勿删。

- [保留] core.qt_types (core/qt_types.py)
- [保留] core.signal.factory (core/signal/factory.py)
- [保留] db.init_database_and_tables (db/init_database_and_tables.py)
- [保留] distributed_node.start_node (distributed_node/start_node.py)
- [保留] examples.auto_jit_examples (examples/auto_jit_examples.py)
- [保留] examples.data_access_best_practices (examples/data_access_best_practices.py)
- [保留] examples.demo_backtest (examples/demo_backtest.py)
- [保留] examples.sector_fund_flow_example (examples/sector_fund_flow_example.py)
- [保留] gui.dialogs._deprecated.database_admin_dialog (gui/dialogs/_deprecated/database_admin_dialog.py)
- [保留] gui.widgets.tdx_server_manager_widget (gui/widgets/tdx_server_manager_widget.py)
- [保留] plugins.data_sources.bond (plugins/data_sources/bond/__init__.py)
- [保留] plugins.data_sources.commodity (plugins/data_sources/commodity/__init__.py)
- [保留] plugins.data_sources.crypto (plugins/data_sources/crypto/__init__.py)
- [保留] plugins.data_sources.crypto.binance_plugin (plugins/data_sources/crypto/binance_plugin.py)
- [保留] plugins.data_sources.crypto.coinbase_plugin (plugins/data_sources/crypto/coinbase_plugin.py)
- [保留] plugins.data_sources.crypto.crypto_universal_plugin (plugins/data_sources/crypto/crypto_universal_plugin.py)
- [保留] plugins.data_sources.crypto.okx_plugin (plugins/data_sources/crypto/okx_plugin.py)
- [保留] plugins.data_sources.custom (plugins/data_sources/custom/__init__.py)
- [保留] plugins.data_sources.forex (plugins/data_sources/forex/__init__.py)
- [保留] plugins.data_sources.futures (plugins/data_sources/futures/__init__.py)
- [保留补依赖] plugins.data_sources.stock.baostock_plugin (plugins/data_sources/stock/baostock_plugin.py) — SDK 已装 0.9.4，本机 login 超时（public-api.baostock.com:10030 不通）未供数，健康检查改诚实
- [保留] plugins.data_sources.stock.eastmoney_plugin (plugins/data_sources/stock/eastmoney_plugin.py)
- [保留] plugins.data_sources.stock.sina_plugin (plugins/data_sources/stock/sina_plugin.py)
- [保留] plugins.data_sources.stock_international (plugins/data_sources/stock_international/__init__.py)
- [保留] plugins.data_sources.stock_international.yahoo_finance_plugin (plugins/data_sources/stock_international/yahoo_finance_plugin.py)
- [保留] plugins.indicators.macd_indicator (plugins/indicators/macd_indicator.py)
- [保留] plugins.indicators.rsi_indicator (plugins/indicators/rsi_indicator.py)
- [保留] scripts.bench_blit_perf (scripts/bench_blit_perf.py)
- [保留] scripts.verify_intraday_vwap (scripts/verify_intraday_vwap.py)
- [保留] tools.indicator_metadata_audit (tools/indicator_metadata_audit.py)
- [保留] tools.quick_table_check (tools/quick_table_check.py)
- [保留] tools.service_dispose_audit (tools/service_dispose_audit.py)
- [保留] utils.fix_png_iccp (utils/fix_png_iccp.py)

## R7 处理记录（2026-12-29）
- 登记未接 9 项：逐项复核，生产消费者仍为 0，保持登记未接（ai_multimodal 付费 key、akshare 代理池、db 监控、信号聚合唯一入口、性能基线、进度持久化、utils 三件套解耦）；不为接线而接线。
- 重写 16 项：market_sentiment 假回退 0.65 修为 unavailable/None；ai_market_news 加 SSRF 防护；auto_ml_optimizer KFold 时序泄漏改 TimeSeriesSplit；wenhua 端点未验证明示（mock 合约本已返回空）；level2 保持标注未接入。其余（ai_alert/ai_kg/ai_rebalance/auto_training/indicator_dependency/master_init/start_production/3 dialog/universal_network/generate_ai_models）保持登记待重写，生产消费者 0。

## 批次4 处理记录（2026-12-30）
- 未接 9 项子集：performance_baseline 接本地基线文件比对（独立模块+测试+服务委托）；其余 8 项生产消费者仍 0，保持登记未接。
- 重写 16 项子集：generate_ai_models/master_init 诚实标注+禁用入口（不删）；auto_training_pipeline 关 auto_deploy 默认+pickle fail-closed；其余保持登记待重写。
- huobi 台账过期已修正（a8a77ce 已恢复）。
