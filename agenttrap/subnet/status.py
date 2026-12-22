"""What the blockchain shows about the subnet: python -m agenttrap.subnet.status"""
import asyncio

import bittensor as bt

from .chain import Settings


async def main():
    s = Settings()
    async with bt.Subtensor(s.network) as client:
        mg = await client.subnets.metagraph(netuid=s.netuid, commitments=False)
        if mg is None:
            raise SystemExit(f"subnet {s.netuid} does not exist on {s.network}")
        print(f"subnet {s.netuid} on {s.network}, block {mg.block}")
        for n in mg.neurons:
            role = "validator" if n.validator_permit else "miner"
            print(f"uid {n.uid:<3} {role:<9} {n.hotkey[:10]}…  share of miner rewards {100 * n.incentive:5.1f}%  address {n.axon or '-'}  updated {mg.block - n.last_update} blocks ago")


if __name__ == "__main__":
    asyncio.run(main())
