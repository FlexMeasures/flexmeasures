def test_readiness_field_aliases(client, monkeypatch, app):
    from flexmeasures.api.v3_0 import health

    monkeypatch.setattr(health, "_check_sql_database", lambda: True)
    monkeypatch.setattr(health, "_check_redis", lambda: False)
    monkeypatch.setitem(app.config, "FLEXMEASURES_REDIS_PASSWORD", "configured")
    response = client.get("/api/v3_0/health/ready")
    assert response.status_code == 503
    assert response.json["database-sql"] is response.json["database_sql"] is True
    assert response.json["database-redis"] is response.json["database_redis"] is False

    monkeypatch.setitem(app.config, "FLEXMEASURES_REDIS_PASSWORD", None)
    response = client.get("/api/v3_0/health/ready")
    assert response.status_code == 200
    assert "database-redis" not in response.json
    assert "database_redis" not in response.json
