"""批次7: API/分布式 P0 回归。"""
import ast
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]


def test_backtest_no_undefined_param_space():
    src = (ROOT / "api_server.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "run_backtest":
            names = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
            assert "param_space" not in names
            return
    raise AssertionError("run_backtest not found")


def test_udp_discovery_not_active_no_callback():
    from core.services.distributed_service import NodeDiscovery
    d = NodeDiscovery.__new__(NodeDiscovery)
    d.discovered_nodes = {}
    d.callbacks = [lambda n: (_ for _ in ()).throw(AssertionError("cb"))]
    d._process_node_info(
        {"node_id": "evil", "port": 8889, "capabilities": ["backtest"]},
        "192.168.1.50")
    node = d.discovered_nodes["evil"]
    assert node.status == "discovered"


def test_udp_discovery_rejects_bad_port_and_caps():
    from core.services.distributed_service import NodeDiscovery
    d = NodeDiscovery.__new__(NodeDiscovery)
    d.discovered_nodes = {}
    d.callbacks = []
    d._process_node_info({"node_id": "a", "port": 99999}, "1.2.3.4")
    d._process_node_info(
        {"node_id": "b", "port": 8889, "capabilities": "x"}, "1.2.3.4")
    assert d.discovered_nodes == {}


def test_heartbeat_rejects_bad_port_host():
    from core.services.distributed_service import (
        DistributedTaskScheduler, NodeInfo)
    s = DistributedTaskScheduler.__new__(DistributedTaskScheduler)
    import threading
    s._lock = threading.Lock()
    s.nodes = {"n1": NodeInfo(node_id="n1", ip_address="10.0.0.2",
                              port=8889, status="active")}
    # 坏host/port整包拒绝(原子校验),节点记录不被部分改写
    assert s.node_heartbeat(
        {"node_id": "n1", "host": "evil.com/x", "port": 99999,
         "capabilities": ["ok"]}) is False
    assert s.nodes["n1"].ip_address == "10.0.0.2"
    assert s.nodes["n1"].port == 8889
    assert s.nodes["n1"].capabilities != ["ok"]
