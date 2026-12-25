"""Create the subnet and its miners on testnet, in one command: python -m agenttrap.subnet.deploy

Safe to run again: it saves its progress in .env.<network> and never registers a second subnet.
Coldkeys are used here only. The miner and the validator run with hotkeys.
"""
import asyncio
import math
import sys
import time
from pathlib import Path

import bittensor as bt

from .chain import Settings, env

MINERS = int(env("N_MINERS", "5"))
FUND = float(env("MINER_FUND_TAO", "0.1"))      # enough for the registrations and the fees of the miners
FAST_HALF_LIFE = 10       # blocks: the entry price goes from 1 TAO to almost nothing in about 20 minutes
MAX_COST = float(env("MAX_COST_TAO", "1.5"))    # never pay more than this for the subnet


TIP_RAO = int(float(env("TIP_TAO", "0.2")) * 1e9)   # small tip: several teams want the same block


def say(text):
    print(text, flush=True)


async def slot(client):
    """Blocks to wait: the whole network accepts one new subnet per period."""
    limit = int(await client.query(("SubtensorModule", "NetworkRateLimit")) or 0)
    last = int(await client.query(("SubtensorModule", "LastRateLimitedBlock"), [{"NetworkLastRegistered": None}]) or 0)
    return max(0, last + limit - await client.block()) if limit else 0


async def register_subnet(client, owner, address, save):
    cost = float((await client.subnets.subnet_registration_cost()).tao)
    have = float((await client.balances.get(address)).tao)
    say(f"Solde : {have:.4f} TAO | coût du subnet : {cost:.4f} TAO")
    if cost > MAX_COST:
        sys.exit(f"Le coût dépasse la limite de {MAX_COST} TAO. Rien n'a été dépensé.")
    need = cost + FUND + TIP_RAO / 1e9 + 0.05
    if have < need:
        sys.exit(f"Il faut au moins {need:.2f} TAO de test sur {address}. Rien n'a été dépensé.")
    if env("YES") != "1" and input(f"Créer le subnet pour {cost:.2f} TAO de test, plus {TIP_RAO / 1e9:.2f} de pourboire pour passer devant les autres (non remboursables) ? Tape oui : ").strip().lower() != "oui":
        sys.exit("Annulé. Rien n'a été dépensé.")
    before = await owned(client, address)
    while True:
        try:
            mine = [n for n in await owned(client, address) if n not in before]
            if mine:
                save(mine[-1])
                return mine[-1]
            wait = await slot(client)
            if wait > 3:
                say(f"[{time.strftime('%H:%M')}] Prochain créneau dans {wait} blocs (~{wait * 12 // 60} min). Laisse cette fenêtre ouverte.")
                await asyncio.sleep(min(300, max(1, (wait - 3) * 12)))
                continue
            cost = float((await client.subnets.subnet_registration_cost()).tao)
            if cost > MAX_COST:
                sys.exit(f"Le coût est monté à {cost:.2f} TAO, au-dessus de la limite de {MAX_COST}. Rien n'a été dépensé.")
            say(f"[{time.strftime('%H:%M:%S')}] Le créneau s'ouvre : je tente ma chance.")
            say(await grab(client, owner, address))
        except Exception as e:                # a short network cut must not end a long wait
            say(f"Connexion coupée ({type(e).__name__}). Nouvel essai dans 5 secondes.")
            await asyncio.sleep(5)


async def owned(client, address):
    """Subnets of this account, read on chain: the only proof that a payment worked."""
    return sorted(int(n) for n, o in await client.query_map(("SubtensorModule", "SubnetOwner")) if str(o) == address)


async def last_registration(client):
    return int(await client.query(("SubtensorModule", "LastRateLimitedBlock"), [{"NetworkLastRegistered": None}]) or 0)


async def grab(client, owner, address):
    """Send the registration again and again around the opening block.

    The slot is taken in its very first block, so the usual path (preview, fee, send) is too slow.
    A request sent too early is refused by the node, free of charge. Each try has a slightly
    different tip, because nodes ignore a request they have already refused.
    """
    raw, start, seen, error = client._substrate.raw, await last_registration(client), "", ""
    call = await client._substrate.compose(bt.calls.SubtensorModule.register_network(hotkey=owner.hotkey.ss58_address))
    nonce = first = int((await client.query(("System", "Account"), [address]))["nonce"])
    for n in range(90):
        try:
            signed = await raw.sign_without_nonce_tracking(call, owner.coldkey, nonce=nonce, tip=TIP_RAO + n)
            await raw.submit_extrinsic(signed)
            seen = "demande acceptée par le réseau"
        except Exception as e:
            error = str(e) or type(e).__name__
        await asyncio.sleep(1)
        if n % 3 == 2:
            if await last_registration(client) != start:
                await asyncio.sleep(3)
                return "Le créneau vient d'être attribué. Je regarde si c'est à nous..."
            nonce = int((await client.query(("System", "Account"), [address]))["nonce"])
            if nonce - first >= 3:       # each refusal on chain costs a small fee: do not insist
                sys.exit("La blockchain refuse la création (seuls de petits frais ont été payés). Envoie ce message à Claude.")
    return f"Toujours rien ({seen or error[:120]}). Je continue."


async def retry(what, action, tries=6):
    for n in range(tries):
        try:
            r = await action()
            if r.success:
                return r
            error = r.message
        except Exception as e:
            error = str(e) or type(e).__name__
        say(f"  {what} : essai {n + 1} refusé ({str(error)[:110]})")
        await asyncio.sleep(6)
    return None


async def wait_for_price(client, key, netuid, wallets, dest):
    """A new subnet asks 1 TAO per miner, then the price falls by half every BurnHalfLife blocks.

    The owner may shorten that delay. We do it, then wait until our small miner wallet can pay.
    """
    asked = False
    while True:
        try:
            mg = await client.subnets.metagraph(netuid=netuid, commitments=False)
            left = sum(1 for w in wallets if not mg.by_hotkey(w.hotkey.ss58_address))
            price = int(await client.query(("SubtensorModule", "Burn"), [netuid])) / 1e9
            half = int(await client.query(("SubtensorModule", "BurnHalfLife"), [netuid]))
            have = float((await client.balances.get(dest)).tao)
            need = price * sum(1.27 ** i for i in range(left)) + 0.006 * left      # each entry raises the price by 26 %
            if not left or need <= have:
                return
            if half > FAST_HALF_LIFE and not asked:
                call = bt.calls.AdminUtils.sudo_set_burn_half_life(netuid=netuid, burn_half_life=FAST_HALF_LIFE)
                asked = bool(await retry("baisse du prix d'entrée", lambda: client.submit_call(call, key), 3))
                continue
            blocks = half * math.log2(price / max(1e-9, (have - 0.006 * left) / sum(1.27 ** i for i in range(left))))
            say(f"[{time.strftime('%H:%M')}] Entrée d'un mineur : {price:.4f} TAO, encore trop cher. Le prix baisse tout seul, encore ~{max(1, round(blocks / 5))} min.")
        except Exception as e:
            say(f"Connexion coupée ({type(e).__name__}). Nouvel essai.")
        await asyncio.sleep(60)


async def deploy():
    s = Settings()
    file = Path(f".env.{s.network}")
    owner = s.load_wallet()
    address = owner.coldkeypub.ss58_address
    say(f"Propriétaire : {address}\nValidateur : {owner.hotkey.ss58_address}\nRéseau : {s.network}")
    key = owner.unlock_coldkey()      # the only password prompt: every later step signs with this open key
    say("Portefeuille ouvert. Le mot de passe ne sera plus demandé.")

    def save(netuid):
        file.write_text(f"BT_NETWORK={s.network}\nNETUID={netuid}\nBT_WALLET_PATH={s.wallet_path}\nOWNER_WALLET={s.wallet}\n"
                        f"OWNER_HOTKEY={s.hotkey}\nMINER_WALLET={s.wallet}_miners\n", encoding="utf-8")

    async with bt.Subtensor(s.network) as client:
        saved = dict(x.split("=", 1) for x in file.read_text(encoding="utf-8").splitlines() if "=" in x) if file.exists() else {}
        netuid = int(saved.get("NETUID") or s.netuid or 0) or await register_subnet(client, owner, address, save)
        save(netuid)
        say(f"\n>>> SUBNET {netuid} <<<  (noté dans {file})\n")
        started = await client.query(("SubtensorModule", "SubtokenEnabled"), [netuid])
        if not started and not await retry("démarrage des récompenses", lambda: client.execute(bt.StartCall(netuid=netuid), key), 2):
            say("  Déjà démarré, ou pas encore permis : relance cette commande dans une heure, sans risque.")

        # Miners need their own coldkey: what an owner's miner earns is burned.
        name = f"{s.wallet}_miners"
        wallets = [bt.Wallet(name=name, hotkey=f"m{i + 1}", path=s.wallet_path) for i in range(MINERS)]
        folder = Path(s.wallet_path).expanduser() / name
        if not (folder / "coldkey").exists():
            wallets[0].create_new_coldkey(use_password=False, suppress=True)     # test money only
        for i, w in enumerate(wallets):
            if not (folder / "hotkeys" / f"m{i + 1}").exists():
                w.create_new_hotkey(use_password=False, suppress=True)
        dest = wallets[0].coldkeypub.ss58_address
        if float((await client.balances.get(dest)).tao) < FUND / 2:
            if not await retry("envoi de TAO aux mineurs", lambda: client.execute(bt.Transfer(dest_ss58=dest, amount_tao=bt.tao(FUND)), key)):
                sys.exit("Les mineurs n'ont pas de TAO. Relance cette commande : elle reprendra ici.")
        await wait_for_price(client, key, netuid, wallets, dest)
        for i, w in enumerate(wallets):
            here = lambda mg: mg.by_hotkey(w.hotkey.ss58_address)
            for _ in range(15):
                if here(await client.subnets.metagraph(netuid=netuid, commitments=False)):
                    say(f"  mineur m{i + 1} inscrit")
                    break
                await retry("inscription d'un mineur", lambda: client.execute(bt.BurnedRegister(netuid=netuid), w), 1)
                await asyncio.sleep(3)
            else:
                sys.exit("Un mineur n'est pas inscrit. Relance la même commande : elle reprendra ici.")
        if not await client.query(("SubtensorModule", "SubtokenEnabled"), [netuid]):
            sys.exit("Les récompenses ne sont pas encore démarrées. Relance la même commande dans une heure, sans risque.")
    say("\nTerminé. Lance maintenant :  bash testnet.sh mineurs   puis   bash testnet.sh validateur")


if __name__ == "__main__":
    asyncio.run(deploy())
