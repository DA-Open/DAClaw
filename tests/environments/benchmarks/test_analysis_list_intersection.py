def test_list_intersection_is_only_a_bound(tmp_path):
    import duckdb
    from harness.tools.connectors.data import register_source

    path = tmp_path / "rotas.parquet"
    with duckdb.connect() as conn:
        conn.sql("""SELECT * FROM (VALUES (['north'], []), ([], ['driver']),
                     (['west'], ['courier']), (NULL, ['lead'])) AS rota(areas, roles)""").write_parquet(str(path))
    note = register_source(path, "parquet", "rota", [], None)["list_scope"]
    assert "#1 NULL=1, []=1" in note and "#2 NULL=0, []=1" in note
    assert "at most 1/4" in note
    assert "driver" not in note and "courier" not in note
