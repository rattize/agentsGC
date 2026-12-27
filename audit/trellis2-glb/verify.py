"""Check a real GLB in a temporary loopback Studio and a stdio MCP client."""
from pathlib import Path
import hashlib
import sys
import tempfile
import httpx
from tests.integration.support import OPERATOR, assert_contract
from tests.e2e.test_mcp_stdio import api_server, mcp, _token_file, _assert_success

def main(path):
    data = path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        token = _token_file(root, OPERATOR["Authorization"].split()[1])
        with api_server(root) as base, httpx.Client(base_url=base, trust_env=False, headers=OPERATOR) as api:
            response = api.post("/v1/assets", params={"project_id": "demo", "filename": "crown.glb"},
                                headers={"Idempotency-Key": "trellis2-glb-import-01"}, content=data)
            assert response.status_code == 201, response.status_code
            asset = response.json()
            assert_contract("Asset", asset)
            assert asset["origin"] == "imported" and not asset["mock"] and asset["sha256"] == digest
            endpoint = f"/v1/assets/{asset['id']}/content"
            content = api.get(endpoint)
            assert content.status_code == 200 and content.content == data
            with mcp(base, token) as client:
                assert client.initialize()["serverInfo"]
                args = {"asset_id": asset["id"]}
                result = _assert_success(client.call_tool("get_asset", args), "get_asset")
                assert result["sha256"] == digest
                inspection = _assert_success(client.call_tool("inspect_asset", args), "inspect_asset")
                assert_contract("Inspection", inspection)
                assert inspection["asset_id"] == asset["id"]
            print("REST import/content, stdio MCP get/inspect PASS", digest)

if __name__ == "__main__":
    main(Path(sys.argv[1]))
