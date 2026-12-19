import asyncio
import pytest
from unittest.mock import AsyncMock, patch, MagicMock
from datetime import datetime, timedelta, timezone
import httpx

from monitor import (
    check_http_service,
    perform_health_check,
    handle_incident,
    run_health_checks,
    cleanup_old_checks
)
from database import Service, HealthCheck, Incident


def streaming_response(status_code):
    response = MagicMock()
    response.status_code = status_code
    response.next_request = None
    response.aread = AsyncMock()
    response.aclose = AsyncMock()
    return response

@pytest.mark.asyncio
async def test_check_http_service_success():
    mock_response = streaming_response(200)

    with patch("httpx.AsyncClient.send", return_value=mock_response) as send:
        status, response_time, status_code, error = await check_http_service("https://example.com")

        assert status == "up"
        assert response_time > 0
        assert status_code == 200
        assert error is None
        send.assert_awaited_once()
        request = send.await_args.args[0]
        assert request.method == "GET"
        assert request.url == httpx.URL("https://example.com")
        assert request.extensions["timeout"]["read"] == 10
        send.assert_awaited_once_with(request, stream=True, follow_redirects=False)
        mock_response.aread.assert_not_awaited()
        mock_response.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_check_http_service_404():
    mock_response = streaming_response(404)

    with patch("httpx.AsyncClient.send", return_value=mock_response):
        status, response_time, status_code, error = await check_http_service("https://example.com")

        assert status == "down"
        assert response_time > 0
        assert status_code == 404
        assert "HTTP 404" in error

@pytest.mark.asyncio
async def test_check_http_service_timeout():
    with patch("httpx.AsyncClient.send", side_effect=httpx.TimeoutException("Timeout")):
        status, response_time, status_code, error = await check_http_service("https://example.com")

        assert status == "down"
        assert response_time is None
        assert status_code is None
        assert error == "Connection timeout"

@pytest.mark.asyncio
async def test_check_http_service_has_absolute_deadline():
    async def never_returns(*args, **kwargs):
        await asyncio.Event().wait()

    with patch("httpx.AsyncClient.send", side_effect=never_returns):
        status, response_time, status_code, error = await check_http_service(
            "https://example.com",
            timeout=0.25,
        )

        assert status == "down"
        assert response_time is None
        assert status_code is None
        assert error == "Connection timeout"

@pytest.mark.asyncio
async def test_check_http_service_connection_error():
    with patch("httpx.AsyncClient.send", side_effect=httpx.ConnectError("Connection failed")):
        status, response_time, status_code, error = await check_http_service("https://example.com")

        assert status == "down"
        assert response_time is None
        assert status_code is None
        assert "Connection error" in error

@pytest.mark.asyncio
async def test_check_http_service_redirect():
    redirect_response = streaming_response(301)
    redirect_response.next_request = httpx.Request("GET", "https://redirect.example/")

    with patch("httpx.AsyncClient.send", return_value=redirect_response) as send:
        status, response_time, status_code, error = await check_http_service("https://example.com")

        assert status == "up"
        assert status_code == 301
        assert error is None
        send.assert_awaited_once()
        request = send.await_args.args[0]
        assert request.url == httpx.URL("https://example.com")
        send.assert_awaited_once_with(request, stream=True, follow_redirects=False)
        redirect_response.aread.assert_not_awaited()
        redirect_response.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_perform_health_check(test_service):
    mock_response = streaming_response(200)

    with patch("httpx.AsyncClient.send", return_value=mock_response):
        check = await perform_health_check(test_service)

        assert check.service_id == test_service.id
        assert check.status == "up"
        assert check.response_time > 0
        assert check.status_code == 200

@pytest.mark.asyncio
async def test_direct_check_keeps_service_identity(test_service, test_health_check, monkeypatch):
    from config import settings

    original = test_service.url
    monkeypatch.setattr(settings, "CHECK_PATHS", {original: "/app/"})
    with patch("httpx.AsyncClient.send", return_value=streaming_response(200)) as send:
        check = await perform_health_check(test_service)
    send.assert_awaited_once()
    assert send.await_args.args[0].url == httpx.URL("https://example.com/app/")
    assert test_service.url == original
    assert check.service_id == test_health_check.service_id


@pytest.mark.asyncio
async def test_handle_incident_create_new(test_db, test_service):
    await handle_incident(test_db, test_service, "down")
    await test_db.commit()

    from sqlalchemy import select
    result = await test_db.execute(
        select(Incident).where(Incident.service_id == test_service.id)
    )
    incident = result.scalar_one()

    assert incident.status == "ongoing"
    assert incident.description == f"{test_service.name} is down"

@pytest.mark.asyncio
async def test_handle_incident_resolve_existing(test_db, test_service, test_incident):
    await handle_incident(test_db, test_service, "up")
    await test_db.commit()

    from sqlalchemy import select
    result = await test_db.execute(
        select(Incident).where(Incident.id == test_incident.id)
    )
    incident = result.scalar_one()

    assert incident.status == "resolved"
    assert incident.ended_at is not None
    assert incident.duration is not None

@pytest.mark.asyncio
async def test_handle_incident_already_down(test_db, test_service, test_incident):
    from sqlalchemy import select

    result_before = await test_db.execute(
        select(Incident).where(Incident.service_id == test_service.id)
    )
    count_before = len(result_before.scalars().all())

    await handle_incident(test_db, test_service, "down")
    await test_db.commit()

    result_after = await test_db.execute(
        select(Incident).where(Incident.service_id == test_service.id)
    )
    count_after = len(result_after.scalars().all())

    assert count_after == count_before

@pytest.mark.asyncio
async def test_run_health_checks_integration(test_db, test_service):
    mock_response = streaming_response(200)

    with patch("httpx.AsyncClient.send", return_value=mock_response):
        with patch('monitor.AsyncSessionLocal') as mock_session:
            mock_session.return_value.__aenter__.return_value = test_db

            await run_health_checks()

            from sqlalchemy import select
            result = await test_db.execute(
                select(HealthCheck).where(HealthCheck.service_id == test_service.id)
            )
            checks = result.scalars().all()

            assert len(checks) > 0

@pytest.mark.asyncio
async def test_run_health_checks_starts_services_concurrently():
    services = [MagicMock(id=1), MagicMock(id=2)]
    query_result = MagicMock()
    query_result.scalars.return_value.all.return_value = services
    db = MagicMock()
    db.execute = AsyncMock(return_value=query_result)
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    started = []
    all_started = asyncio.Event()

    async def controlled_check(service):
        started.append(service.id)
        if len(started) == len(services):
            all_started.set()
        await all_started.wait()
        return MagicMock(status="up", response_time=1.0)

    with patch('monitor.AsyncSessionLocal') as mock_session:
        mock_session.return_value.__aenter__.return_value = db
        with patch('monitor.perform_health_check', side_effect=controlled_check):
            with patch('monitor.handle_incident', new_callable=AsyncMock):
                await asyncio.wait_for(run_health_checks(), timeout=1)

    assert sorted(started) == [1, 2]
    db.commit.assert_awaited_once()

@pytest.mark.asyncio
async def test_cleanup_old_checks(test_db, test_service):
    old_check = HealthCheck(
        service_id=test_service.id,
        timestamp=datetime.now(timezone.utc) - timedelta(days=35),
        status="up",
        response_time=100.0,
        status_code=200
    )
    test_db.add(old_check)
    await test_db.commit()

    with patch('monitor.AsyncSessionLocal') as mock_session:
        mock_session.return_value.__aenter__.return_value = test_db

        await cleanup_old_checks(days=30)

        from sqlalchemy import select
        result = await test_db.execute(
            select(HealthCheck).where(HealthCheck.service_id == test_service.id)
        )
        checks = result.scalars().all()

        assert len(checks) == 0
