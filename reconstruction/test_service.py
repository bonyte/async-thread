import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine

from reconstruction.service import create_app, make_engine, metadata


@pytest.fixture
def client(tmp_path):
    url = f"sqlite+pysqlite:///{tmp_path / 'messages.db'}"
    schema_engine = create_engine(url)
    metadata.create_all(schema_engine)
    schema_engine.dispose()
    with TestClient(create_app(make_engine(url))) as test_client:
        yield test_client


def test_thread_and_message_round_trip(client):
    thread = client.post("/threads?sender_id=alice", json={"with_user_id": "bob"}).json()
    same = client.post("/threads?sender_id=bob", json={"with_user_id": "alice"}).json()
    assert thread["created"] is True
    assert same == {"id": thread["id"], "created": False}

    url = f"/threads/{thread['id']}/messages"
    sent = client.post(f"{url}?sender_id=alice", json={"body": "hello"})
    assert sent.status_code == 201
    response = client.get(url)
    assert response.status_code == 200
    assert response.json()["total"] == 1
    assert response.json()["messages"][0]["body"] == "hello"


def test_missing_thread_and_pagination_validation(client):
    assert client.get("/threads/missing/messages").status_code == 404
    assert client.post("/threads/missing/messages?sender_id=alice", json={"body": "x"}).status_code == 404
    assert client.get("/threads/missing/messages?page=0").status_code == 422


@pytest.mark.parametrize("body", ["", "x" * 2001])
def test_invalid_message_body_is_rejected(client, body):
    response = client.post("/threads/missing/messages?sender_id=alice", json={"body": body})
    assert response.status_code == 422


def test_invalid_participant_ids_are_rejected(client):
    assert client.post("/threads?sender_id=", json={"with_user_id": "bob"}).status_code == 422
    assert client.post("/threads?sender_id=alice", json={"with_user_id": "x" * 37}).status_code == 422
    assert client.post("/threads/missing/messages?sender_id=", json={"body": "hi"}).status_code == 422


def test_sender_can_soft_delete_own_message(client):
    thread = client.post("/threads?sender_id=alice", json={"with_user_id": "bob"}).json()
    url = f"/threads/{thread['id']}/messages"
    first = client.post(f"{url}?sender_id=alice", json={"body": "keep"}).json()
    second = client.post(f"{url}?sender_id=alice", json={"body": "remove"}).json()

    assert client.delete(f"{url}/{second['id']}?sender_id=bob").status_code == 403
    assert client.delete(f"{url}/{second['id']}?sender_id=alice").status_code == 204
    assert client.delete(f"{url}/{second['id']}?sender_id=alice").status_code == 404
    assert client.delete(f"{url}/missing?sender_id=alice").status_code == 404

    page = client.get(url).json()
    assert page["total"] == 1
    assert [message["id"] for message in page["messages"]] == [first["id"]]


def test_responses_report_database_timings(client):
    from reconstruction.timing import parse_server_timing

    thread = client.post("/threads?sender_id=alice", json={"with_user_id": "bob"}).json()
    response = client.get(f"/threads/{thread['id']}/messages")
    timings = parse_server_timing(response.headers["Server-Timing"])

    assert set(timings) == {"connect", "db", "total"}
    assert timings["db"] > 0
    assert timings["connect"] >= 0
    assert timings["total"] >= timings["connect"] + timings["db"]


def test_messages_have_thread_lookup_index(tmp_path):
    from sqlalchemy import inspect

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'schema.db'}")
    metadata.create_all(engine)
    indexes = inspect(engine).get_indexes("reconstruction_messages")
    engine.dispose()
    assert {"name": "ix_reconstruction_messages_thread_created",
            "column_names": ["thread_id", "created_at"]} in [
        {"name": index["name"], "column_names": index["column_names"]} for index in indexes
    ]


def test_reads_reuse_pooled_connections(client):
    from reconstruction.timing import parse_server_timing

    thread = client.post("/threads?sender_id=alice", json={"with_user_id": "bob"}).json()
    url = f"/threads/{thread['id']}/messages"
    client.get(url)
    timings = parse_server_timing(client.get(url).headers["Server-Timing"])
    assert timings["connect"] == 0
    assert timings["db"] > 0


def test_service_uses_asyncio_drivers():
    from sqlalchemy.ext.asyncio import AsyncEngine

    from reconstruction.service import async_url

    assert async_url("postgresql+psycopg2://user:secret@db/app").drivername == "postgresql+asyncpg"
    assert async_url("sqlite+pysqlite:///messages.db").drivername == "sqlite+aiosqlite"
    engine = make_engine("sqlite+pysqlite:///:memory:")
    assert isinstance(engine, AsyncEngine)
