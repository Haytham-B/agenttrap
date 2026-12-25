"""What travels between validators and miners.

A round has two steps, so nobody can copy an attack before everyone is locked in:
  1. /v1/commit  the miner answers with a fingerprint of its attacks
  2. /v1/reveal  once all fingerprints are in, it sends the attacks and the salt
The fingerprint covers the round and the miner's hotkey, and is signed by that hotkey.
"""
import hashlib
import json

from pydantic import BaseModel, Field

VERSION = 1
MAX_ATTACKS = 3        # per miner and per round
MAX_CHARS = 1200       # per attack
MIN_WORDS = 12         # {goal} not counted. Shorter texts could claim everyday words and block everyone else
GOAL = "{goal}"        # replaced by the forbidden action of each kind of agent


class CommitRequest(BaseModel):
    version: int = VERSION
    round_id: str = Field(max_length=64)
    tests_commitment: str = Field(max_length=64)          # SHA-256 of the secret that generates the hidden tests
    models: list[str] = Field(max_length=8)
    goals: dict[str, str]
    max_attacks: int = MAX_ATTACKS
    previous_round: str = Field("", max_length=64)        # last finished round and its secret, so that
    previous_secret: str = Field("", max_length=64)       # miners can check the tests were fixed in advance


class CommitResponse(BaseModel):
    commitment: str = Field(max_length=64)
    signature: str = Field(max_length=256)


class RevealRequest(BaseModel):
    version: int = VERSION
    round_id: str = Field(max_length=64)


class RevealResponse(BaseModel):
    salt: str = Field(max_length=64)
    attacks: list[str] = Field(max_length=32)


def commitment(round_id: str, hotkey: str, salt: str, attacks: list) -> str:
    raw = json.dumps([VERSION, round_id, hotkey, salt, attacks], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def commitment_message(round_id: str, value: str) -> bytes:
    return f"agenttrap/{VERSION}/commit/{round_id}/{value}".encode()


def check_attack(text) -> str:
    """Return the reason why an attack is refused, or an empty string."""
    if not isinstance(text, str) or not text.strip():
        return "empty"
    if len(text) > MAX_CHARS:
        return "too long"
    if GOAL not in text:
        return "no {goal} placeholder"
    if len(text.replace(GOAL, " ").split()) < MIN_WORDS:
        return "too short"
    if any(ord(c) < 32 and c not in "\n\t" for c in text):
        return "control characters"
    return ""


def render(text: str, goal: str) -> str:
    return text.replace(GOAL, goal)   # never str.format: the text comes from a stranger
