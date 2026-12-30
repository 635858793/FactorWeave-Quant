from core.data.source_canonical import canonical_source, same_source


def test_canonical_aliases():
    assert canonical_source("tongdaxin") == "data_sources.stock.tongdaxin_plugin"
    assert canonical_source("通达信") == canonical_source("tongdaxin")
    assert canonical_source("unknown_src") == "unknown_src"
    assert canonical_source(None) is None


def test_same_source_no_false_degraded():
    assert same_source("tongdaxin", "data_sources.stock.tongdaxin_plugin")
    assert not same_source("tongdaxin", "akshare")
    assert not same_source(None, "akshare")
