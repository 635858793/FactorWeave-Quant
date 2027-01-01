"""
网络服务模块
"""

from .network_service import NetworkService

_instances = {}  # 进程内缓存:注册失败不每次新建假单例

def get_unified_network_service(service_container=None):
    """
    获取统一的网络服务
    
    Args:
        service_container: 服务容器，如果为None则使用全局容器
        
    Returns:
        NetworkService: 网络服务实例
    """
    from ..containers import get_service_container
    container = service_container or get_service_container()
    
    if container.is_registered(NetworkService):
        return container.resolve(NetworkService)
    _key = id(container)
    if _key in _instances and _instances[_key][0] is container:
        return _instances[_key][1]
    _inst = NetworkService(service_container=container)
    try:
        container.register_instance(NetworkService, _inst)
    except Exception as e:
        # 注册失败明确degraded并进程内缓存同一实例,不假装已注册单例
        _inst._registration_degraded = True
        _inst._registration_error = str(e)
        _instances[_key] = (container, _inst)
        from loguru import logger as _lg
        _lg.warning(f"NetworkService注册失败,进程内缓存degraded实例: {e}")
        return _inst
    _instances[_key] = (container, _inst)
    return _inst

__all__ = ['NetworkService', 'get_unified_network_service']