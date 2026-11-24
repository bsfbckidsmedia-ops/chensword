import asyncio, os, json
import aiohttp
from dotenv import load_dotenv
load_dotenv()

UA = "ChensSword/1.0 (Discord bot; contact: server admin)"
API = "https://api.vrchat.cloud/api/1"
GID = os.getenv("VRCHAT_GROUP_ID")

async def go():
    cookies = {"auth": os.getenv("VRCHAT_AUTH_COOKIE"), "twoFactorAuth": os.getenv("VRCHAT_TFA_COOKIE")}
    async with aiohttp.ClientSession() as s:
        # group info
        async with s.get(f"{API}/groups/{GID}", headers={"User-Agent": UA}, cookies=cookies) as r:
            g = await r.json()
            print("GROUP:", r.status)
            for k in ("name","memberCount","memberLimit","isPrivate","language","description","terms","primaryColor","iconUrl"):
                if k in g: print(f"  {k}: {str(g[k])[:100]}")
            print("  myMember:", json.dumps(g.get("myMember"))[:300])
        # all members, all pages
        offset = 0; total = 0; statuses = {}
        while True:
            async with s.get(f"{API}/groups/{GID}/members", params={"n":100,"offset":offset}, headers={"User-Agent": UA}, cookies=cookies) as r:
                batch = await r.json()
            if not isinstance(batch, list) or not batch: break
            total += len(batch)
            for m in batch:
                st = m.get("membershipStatus","?"); statuses[st] = statuses.get(st,0)+1
            if len(batch) < 100: break
            offset += 100
        print(f"\nMEMBERS returned: {total}  statuses: {statuses}")

asyncio.run(go())
