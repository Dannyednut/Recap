"""
Alchemy Account Abstraction Example:
Prepare and send calls with EIP-7702 + Paymaster policy support.

Requirements:
  - pip install web3 eth-account requests
  - Environment variables:
      ALCHEMY_API_KEY
      ALCHEMY_POLICY_ID
      COMPROMISED_PRIVATE_KEY

This example demonstrates:
  1. `wallet_prepareCalls` → creates a prepared userOp requiring signatures.
  2. Signing both EIP-7702 and userOp requests.
  3. `sendPreparedCalls` → submits signed payload.
"""

import os
import json
import requests
from web3 import Web3
from eth_account import Account
from eth_account.messages import encode_defunct, encode_structured_data

# --- Config ---
ALCHEMY_API_KEY = os.getenv("ALCHEMY_API_KEY")
ALCHEMY_POLICY_ID = os.getenv("ALCHEMY_POLICY_ID")
PRIVATE_KEY = os.getenv("COMPROMISED_PRIVATE_KEY")

CHAIN_RPC = f"https://eth-sepolia.g.alchemy.com/v2/{ALCHEMY_API_KEY}"

if not (ALCHEMY_API_KEY and ALCHEMY_POLICY_ID and PRIVATE_KEY):
    raise SystemExit("Set ALCHEMY_API_KEY, ALCHEMY_POLICY_ID, and COMPROMISED_PRIVATE_KEY env vars")

POLICY_URL = "https://api.g.alchemy.com/v2"
HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json",
    "Authorization": f"Bearer {ALCHEMY_API_KEY}"
}

w3 = Web3(Web3.HTTPProvider(CHAIN_RPC))
acct = Account.from_key(PRIVATE_KEY)
owner_addr = acct.address
chain_id = w3.eth.chain_id


def build_prepare_calls_payload():
    """Build request for prepareCalls"""
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "wallet_prepareCalls",
        "params": [
            {
                "capabilities": {
                    "paymasterService": {"policyId": ALCHEMY_POLICY_ID},
                    "eip7702Auth": True
                },
                "calls": [
                    {
                        "to": "0x0000000000000000000000000000000000000000",
                        "value": "0x0",
                        "data": "0x"
                    }
                ],
                "from": owner_addr,
                "chainId": hex(chain_id)
            }
        ]
    }


def sign_request(sig_request):
    """Sign either EIP712 or personal_sign"""
    if not isinstance(sig_request, dict):
        signable = encode_defunct(hexstr=sig_request)
        return acct.sign_message(signable).signature.hex()

    if "type" in sig_request and "data" in sig_request:
        sig_type = sig_request["type"].lower()
        data = sig_request["data"]

        # EIP712 structured data
        if "712" in sig_type or ("domain" in data and "types" in data and "message" in data):
            try:
                signable = encode_structured_data(data)
                signed = acct.sign_message(signable)
                return signed.signature.hex()
            except Exception as e:
                raise RuntimeError(f"EIP712 signing failed: {e}")

        # Personal sign (EIP191)
        if isinstance(data, dict):
            raw = data.get("raw") or data.get("message") or data.get("payload")
        else:
            raw = data
        signable = encode_defunct(hexstr=raw if isinstance(raw, str) and raw.startswith("0x") else w3.to_hex(text=str(raw)))
        signed = acct.sign_message(signable)
        return signed.signature.hex()

    # fallback raw
    raw = sig_request.get("raw") or sig_request.get("message") or sig_request.get("payload")
    signable = encode_defunct(hexstr=raw if isinstance(raw, str) and raw.startswith("0x") else w3.to_hex(text=str(raw)))
    signed = acct.sign_message(signable)
    return signed.signature.hex()


def main():
    print("📡 Preparing calls via policy endpoint...")
    payload = build_prepare_calls_payload()
    r = requests.post(POLICY_URL, headers=HEADERS, json=payload, timeout=30)

    if not r.ok:
        print(f"❌ prepareCalls error {r.status_code}: {r.text}")
        return

    result = r.json().get("result")
    if not result:
        print("❌ No result in prepareCalls response")
        return

    data_items = result.get("data", [])
    if not data_items:
        print("❌ No data items in result")
        return

    signatures = []
    for i, item in enumerate(data_items):
        sig_req = item.get("signatureRequest") or item.get("data")
        sig = sign_request(sig_req)
        print(f"✅ Signed item {i}: {sig[:12]}...")
        signatures.append(sig)

    send_payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "wallet_sendPreparedCalls",
        "params": [
            {
                "type": "array",
                "data": [
                    {
                        "type": "authorization",
                        "data": result["data"][0]["data"],
                        "chainId": result["data"][0]["chainId"],
                        "signature": signatures[0],
                    },
                    {
                        "type": "user-operation-v070",
                        "data": result["data"][1]["data"],
                        "chainId": result["data"][1]["chainId"],
                        "signature": signatures[1],
                    }
                ]
            }
        ]
    }

    r2 = requests.post(POLICY_URL, headers=HEADERS, json=send_payload, timeout=30)
    print("\n🚀 sendPreparedCalls status:", r2.status_code)
    try:
        print(json.dumps(r2.json(), indent=2))
    except Exception:
        print(r2.text)


if __name__ == "__main__":
    main()
