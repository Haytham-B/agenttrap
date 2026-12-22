"""Bittensor 11 plumbing: settings, metagraph, signed HTTP calls and weights.

Adapted from the MIT-licensed "Bittensor Global Hackathon Track 1 Master Repo" starter kit.
"""
import asyncio
import json
import logging
import os
import socket
import time
from dataclasses import dataclass, field
from pathlib import Path

import bittensor as bt
import httpx
from fastapi import HTTPException, Request

log = logging.getLogger("agenttrap")
MAX_RESPONSE = 64 * 1024   # a miner must not be able to fill the validator's memory


def env(name, default=""):
    return os.environ.get(name) or default


@dataclass
class Settings:
    network: str = field(default_factory=lambda: env("BT_NETWORK", "test"))
    netuid: int = field(default_factory=lambda: int(env("NETUID", "0")))
    wallet: str = field(default_factory=lambda: env("BT_WALLET", "default"))
    hotkey: str = field(default_factory=lambda: env("BT_WALLET_HOTKEY", "default"))
    wallet_path: str = field(default_factory=lambda: env("BT_WALLET_PATH", str(Path.home() / ".bittensor" / "wallets")))
    ollama: str = field(default_factory=lambda: env("OLLAMA_URL", "http://127.0.0.1:11434"))
    models: list = field(default_factory=lambda: env("MODELS", "qwen3:14b,llama3.1:8b").split(","))
    state: Path = field(default_factory=lambda: Path(env("STATE_DIR", ".state")))
    port: int = field(default_factory=lambda: int(env("PORT", "8091")))
    external_ip: str = field(default_factory=lambda: env("EXTERNAL_IP", "auto"))

    def load_wallet(self):
        return bt.Wallet(name=self.wallet, hotkey=self.hotkey, path=self.wallet_path)


def setup_logging():
    logging.basicConfig(level=env("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)


def local_ip():
    """Address of the outgoing interface. No packet is sent. The chain refuses 127.0.0.1."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]


class Metagraph:
    """Cached view of the subnet: public endpoints are limited to about one request per second."""

    def __init__(self, client, netuid, every=60.0):
        self.client, self.netuid, self.every = client, netuid, every
        self.data, self._at, self._lock = None, 0.0, asyncio.Lock()

    async def get(self, force=False):
        async with self._lock:
            if force or self.data is None or time.monotonic() - self._at > self.every:
                data = await self.client.subnets.metagraph(netuid=self.netuid, commitments=False)
                if data is None:
                    raise RuntimeError(f"subnet {self.netuid} does not exist on this network")
                self.data, self._at = data, time.monotonic()
            return self.data


def caller_check(hotkey, metagraph, require_permit=True):
    """FastAPI dependency: only a registered validator, with a valid fresh signature, gets an answer."""

    async def check(request: Request):
        body = await request.body()
        target = request.scope["raw_path"].decode()
        if request.scope.get("query_string"):
            target += "?" + request.scope["query_string"].decode()
        try:
            caller = bt.http_auth.verify(request.headers, body, method=request.method, path=target,
                                         self_hotkey_ss58=hotkey, expected_crypto_type=bt.CRYPTO_SR25519)
        except bt.http_auth.AuthError as e:
            raise HTTPException(401, str(e)) from None
        neuron = (await metagraph.get()).by_hotkey(caller.hotkey_ss58)
        if neuron is None or (require_permit and not neuron.validator_permit):
            raise HTTPException(403, "caller is not a validator of this subnet")
        return caller.hotkey_ss58

    return check


async def signed_post(http, wallet, neuron, path, payload, timeout):
    """Signed POST to a miner. Returns the decoded JSON, or None with a log line."""
    body = json.dumps(payload, separators=(",", ":")).encode()
    headers = {"content-type": "application/json",
               **bt.http_auth.sign(wallet, method="POST", path=path, body=body, receiver_ss58=neuron.hotkey)}

    async def call():
        async with http.stream("POST", f"http://{neuron.axon}{path}", content=body, headers=headers, timeout=timeout) as r:
            data = b""
            async for chunk in r.aiter_bytes():
                data += chunk
                if len(data) > MAX_RESPONSE:
                    raise ValueError("answer too large")
            if r.status_code != 200:
                raise ValueError(f"HTTP {r.status_code}: {data[:120].decode(errors='replace')}")
            return json.loads(data)

    try:
        return await asyncio.wait_for(call(), timeout)   # also stops a miner that sends one byte at a time
    except (httpx.HTTPError, ValueError, asyncio.TimeoutError) as e:
        log.info("uid %s %s: %s", neuron.uid, path, e or type(e).__name__)
        return None


def signature_ok(message: bytes, signature_hex: str, hotkey: str) -> bool:
    try:
        return bool(bt.sp_core.verify(message, bytes.fromhex(signature_hex), hotkey, bt.CRYPTO_SR25519))
    except (ValueError, TypeError):
        return False


async def set_weights(client, wallet, netuid, weights: dict) -> bool:
    uids = sorted(u for u, w in weights.items() if w > 0)
    if not uids:
        return False
    try:
        # bt.SetWeights uses the encrypted commit-reveal path by itself when the subnet enables it.
        result = await client.execute(bt.SetWeights(netuid=netuid, uids=uids, weights=[float(weights[u]) for u in uids]), wallet)
    except Exception as e:  # preflight refusals (rate limit, not registered) are raised
        log.warning("weights not sent: %s", e)
        return False
    if not result.success:
        log.warning("weights refused: %s", result.message)
        return False
    log.info("weights set on chain: %s", {u: round(weights[u], 3) for u in uids})
    return True
