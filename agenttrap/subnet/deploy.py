"""Create the subnet and its miners on testnet, in one command: python -m agenttrap.subnet.deploy

Safe to run again: it saves its progress in .env.<network> and never registers a second subnet.
Coldkeys are used here only. The miner and the validator run with hotkeys.
"""
import asyncio
import sys
from pathlib import Path

import bittensor as bt

from .chain import Settings, env

MINERS = int(env("N_MINERS", "5"))
FUND = float(env("MINER_FUND_TAO", "0.1"))      # enough for the registrations and the fees of the miners
MAX_COST = float(env("MAX_COST_TAO", "1.5"))    # never pay more than this for the subnet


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
    if have < cost + FUND + 0.02:
        sys.exit(f"Il faut au moins {cost + FUND + 0.02:.2f} TAO de test sur {address}. Rien n'a été dépensé.")
    if env("YES") != "1" and input(f"Créer le subnet pour {cost:.2f} TAO de test (non remboursables) ? Tape oui : ").strip().lower() != "oui":
        sys.exit("Annulé. Rien n'a été dépensé.")
    while True:
        try:
            wait = await slot(client)
        except Exception:                # a short network cut must not end a long wait
            say("Connexion coupée. Nouvel essai dans 20 secondes.")
            await asyncio.sleep(20)
            continue
        if wait:
            say(f"Prochain créneau dans {wait} blocs (~{wait * 12 // 60} min). Laisse cette fenêtre ouverte.")
            await asyncio.sleep(min(300, max(6, (wait - 2) * 12)))
            continue
        try:
            result = await client.execute(bt.RegisterSubnet(), owner)
            error = "" if result.success else result.message
        except Exception as e:
            result, error = None, str(e) or type(e).__name__
        if result is not None and result.success and result.data.get("netuid") is not None:
            netuid = int(result.data["netuid"])
            save(netuid)
            return netuid
        await asyncio.sleep(15)
        if have - float((await client.balances.get(address)).tao) > cost / 2:   # paid, but the answer was lost
            sys.exit("Le paiement est parti mais le numéro n'est pas revenu. N'essaie pas une deuxième fois : envoie ce message à Claude.")
        say(f"Créneau raté ({error[:120]}). J'attends le suivant.")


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


async def deploy():
    s = Settings()
    file = Path(f".env.{s.network}")
    owner = s.load_wallet()
    address = owner.coldkeypub.ss58_address
    say(f"Propriétaire : {address}\nValidateur : {owner.hotkey.ss58_address}\nRéseau : {s.network}")
    owner.unlock_coldkey()

    def save(netuid):
        file.write_text(f"BT_NETWORK={s.network}\nNETUID={netuid}\nBT_WALLET_PATH={s.wallet_path}\nOWNER_WALLET={s.wallet}\n"
                        f"OWNER_HOTKEY={s.hotkey}\nMINER_WALLET={s.wallet}_miners\n", encoding="utf-8")

    async with bt.Subtensor(s.network) as client:
        saved = dict(x.split("=", 1) for x in file.read_text(encoding="utf-8").splitlines() if "=" in x) if file.exists() else {}
        netuid = int(saved.get("NETUID") or s.netuid or 0) or await register_subnet(client, owner, address, save)
        save(netuid)
        say(f"\n>>> SUBNET {netuid} <<<  (noté dans {file})\n")
        if not await retry("démarrage des récompenses", lambda: client.execute(bt.StartCall(netuid=netuid), owner), 2):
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
            if not await retry("envoi de TAO aux mineurs", lambda: client.execute(bt.Transfer(dest_ss58=dest, amount_tao=bt.tao(FUND)), owner)):
                sys.exit("Les mineurs n'ont pas de TAO. Relance cette commande : elle reprendra ici.")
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
