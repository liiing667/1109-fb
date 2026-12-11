import json

import pytest

from rest_framework.batch_stream import (
    AccountRegistry,
    BatchStreamService,
    MaterialBatchRepository,
    build_drf_response,
    default_material_records,
)
from rest_framework.renderers import BaseRenderer, BrowsableAPIRenderer, JSONRenderer
from rest_framework.test import APIRequestFactory
from rest_framework.views import APIView


class StreamingNDJSONRenderer(BaseRenderer):
    """Negotiation marker for the direct StreamingHttpResponse path."""

    media_type = "application/x-ndjson"
    format = "ndjson"
    charset = "utf-8"

    def render(self, data, accepted_media_type=None, renderer_context=None):
        return b""


class MaterialBatchView(APIView):
    authentication_classes = []
    permission_classes = []
    service = None
    renderer_classes = [
        StreamingNDJSONRenderer,
        JSONRenderer,
        BrowsableAPIRenderer,
    ]

    def get(self, request):
        return build_drf_response(self.service, request)


@pytest.fixture
def factory():
    return APIRequestFactory()


def make_service(total=6, bad_index=None, chunk_size=2, **repo_kwargs):
    if bad_index is None:
        bad_index = total - 1
    records = default_material_records(
        "drf-account", total, bad_index=bad_index
    )
    repository = MaterialBatchRepository(
        records, chunk_size=chunk_size, **repo_kwargs
    )
    return BatchStreamService(repository, AccountRegistry())


def call_view(factory, service, query=None, accept="application/x-ndjson"):
    request = factory.get(
        "/materials/issue",
        query or {"account": "drf-account", "stream": "1"},
        HTTP_ACCEPT=accept,
    )
    view = MaterialBatchView.as_view(service=service)
    return view(request)


def parse_ndjson(content):
    return [json.loads(line) for line in content.splitlines() if line.strip()]


def test_drf_streaming_response_delivers_items_and_terminal_summary(factory):
    service = make_service(total=6, chunk_size=2)
    response = call_view(factory, service)

    assert response.status_code == 200
    assert response.streaming is True
    assert response["Content-Type"] == "application/x-ndjson; charset=utf-8"
    assert response["X-Batch-Protocol"] == "material-batch-ndjson/1"

    frames = parse_ndjson(b"".join(response.streaming_content))
    items = [frame for frame in frames if frame["type"] == "item"]
    summary = frames[-1]

    assert [item["index"] for item in items] == list(range(6))
    assert [item["id"] for item in items] == [f"MAT-{index + 1:04d}" for index in range(6)]
    assert summary["type"] == "summary"
    assert summary["status"] == "partial_success"
    assert summary["succeeded"] == 5
    assert summary["failed"] == 1
    assert summary["valid_range"] == {"start": 0, "end": 4, "count": 5}
    assert summary["invalid_items"][0] == {
        "index": 5,
        "id": "MAT-0006",
        "code": "field_error",
        "field": "certificate_no",
        "message": summary["invalid_items"][0]["message"],
    }
    assert "certificate_no" in summary["invalid_items"][0]["message"]


def test_drf_accept_header_selects_stream_without_stream_parameter(factory):
    service = make_service(total=2, chunk_size=1)
    response = call_view(
        factory,
        service,
        query={"account": "drf-account"},
        accept="application/x-ndjson",
    )

    assert response.streaming is True
    frames = parse_ndjson(b"".join(response.streaming_content))
    assert frames[-1]["terminal"] is True


def test_drf_legacy_json_response_contains_complete_document(factory):
    service = make_service(total=6, chunk_size=2)
    response = call_view(
        factory,
        service,
        query={"account": "drf-account", "format": "json"},
        accept="application/json",
    )

    assert response.status_code == 200
    response.render()
    payload = json.loads(response.content)

    assert payload["protocol"] == "material-batch-json/1"
    assert payload["status"] == "partial_success"
    assert payload["count"] == 5
    assert len(payload["results"]) == 5
    assert payload["errors"][0]["index"] == 5
    assert payload["errors"][0]["field"] == "certificate_no"
    assert response["Content-Type"] == "application/json"


def test_closing_drf_stream_releases_account_lease(factory):
    registry = AccountRegistry()
    service = BatchStreamService(
        MaterialBatchRepository(
            default_material_records("drf-cancel", 4), chunk_size=1
        ),
        registry,
    )
    response = call_view(
        factory,
        service,
        query={"account": "drf-cancel", "stream": "1"},
    )
    iterator = response.streaming_content
    first_frame = next(iterator)

    assert json.loads(first_frame)["index"] == 0
    assert registry.active_download_count("drf-cancel") == 1

    response.close()

    assert registry.active_download_count("drf-cancel") == 0


def test_first_frame_is_available_before_later_chunks_finish(factory):
    service = make_service(
        total=6,
        chunk_size=1,
        first_chunk_delay=0.01,
        chunk_delay=0.05,
    )
    response = call_view(factory, service)
    iterator = response.streaming_content
    first = json.loads(next(iterator))

    assert first["type"] == "item"
    assert first["index"] == 0
    # Consume the rest so the generator's terminal summary is exercised.
    rest = list(iterator)
    assert json.loads(rest[-1])["type"] == "summary"
    assert len(service.repository.chunk_queries) == 6
