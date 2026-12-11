def test_morrow_and_mcp_import():
    import morrow_mcp
    from mcp.server.fastmcp import FastMCP
    from sites_bot import platforms, external
    from common.answers import AnswerEngine
    assert set(platforms.BOARDS) == {"hirist", "instahyre", "cutshort", "wellfound"}
    assert morrow_mcp.MORROW_ROOT.joinpath("sites_bot").is_dir()
