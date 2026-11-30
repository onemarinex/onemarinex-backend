from fastapi.testclient import TestClient

from app.main import app, origins


def test_cors_allows_only_explicit_origins():
    client = TestClient(app)
    for origin in origins:
        response = client.options("/openapi.json", headers={
            "Origin": origin,
            "Access-Control-Request-Method": "GET",
        })
        assert response.status_code == 200
        assert response.headers["access-control-allow-origin"] == origin
        assert response.headers["access-control-allow-credentials"] == "true"

    for origin in ("https://unrelated.ondigitalocean.app", "https://heyports.com.attacker.test"):
        response = client.options("/openapi.json", headers={
            "Origin": origin,
            "Access-Control-Request-Method": "GET",
        })
        assert response.status_code == 400
        assert "access-control-allow-origin" not in response.headers
        response = client.get("/openapi.json", headers={"Origin": origin})
        assert "access-control-allow-origin" not in response.headers
