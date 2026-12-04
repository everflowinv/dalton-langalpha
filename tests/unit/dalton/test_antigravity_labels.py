import json

import httpx
from langchain_core.messages import HumanMessage

from src.dalton.llm.providers.antigravity.client import ChatAntigravity


def test_request_labels_identify_the_generated_request() -> None:
    client = ChatAntigravity(model="gemini-4-neon-high", api_key="test")
    first = client._build_payload([HumanMessage(content="hello")])
    second = client._build_payload([HumanMessage(content="hello")])

    for payload in (first, second):
        request_uuid = payload["requestId"].split("/")[3]
        request = httpx.Request("POST", client._endpoint(), json=payload)
        body = json.loads(request.content)
        assert body["request"]["labels"] == {"request_id": f"{request_uuid}-0"}
        assert body["model"] == "gemini-4-neon-high"
        assert body["request"]["contents"][0]["parts"][0]["text"] == "hello"

    assert first["request"]["labels"] != second["request"]["labels"]
