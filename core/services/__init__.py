"""Services package: lazy imports (headless API must not pull GUI/heavy deps)."""
import importlib
_MAP={'BaseService':'.base_service','AsyncBaseService':'.base_service','ConfigurableService':'.base_service','CacheableService':'.base_service','StockService':'.stock_service','IndexService':'.index_service','FundService':'.fund_service','BondService':'.bond_service','ChartService':'.chart_service','AnalysisService':'.analysis_service','ConfigService':'.config_service','IndustryService':'.industry_service','UnifiedDataManager':'.unified_data_manager','AssetService':'.asset_service','ServiceBootstrap':'.service_bootstrap','bootstrap_services':'.service_bootstrap','DeepAnalysisFramework':'.deep_analysis_framework','get_deep_analysis_framework':'.deep_analysis_framework','get_performance_coordinator':'.deep_analysis_framework','get_advanced_analytics':'.deep_analysis_framework','get_deep_analysis_service':'.deep_analysis_framework','initialize_deep_analysis_framework':'.deep_analysis_framework','get_framework_status':'.deep_analysis_framework'}
__all__=list(_MAP)
def __getattr__(name):
    if name in _MAP:
        return getattr(importlib.import_module(_MAP[name],__name__),name)
    raise AttributeError(name)
