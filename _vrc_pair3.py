"""VRChat 2FA re-pairing for Chen's Sword (run ~monthly when the TFA cookie expires).
1) py _vrc_pair3.py            -> triggers login, VRChat emails a code to the account
2) py _vrc_pair3.py <code>     -> verifies, prints new cookies for .env
Requires VRCHAT_USERNAME/PASSWORD/GROUP_ID in .env.
"""
import asyncio, base64, urllib.parse, os, sys
import aiohttp
from dotenv import load_dotenv
load_dotenv()

UA = "ChensSword/1.0 (Discord bot; contact: server admin)"
API = "https://api.vrchat.cloud/api/1"

async def go():
    user, pw = os.getenv("VRCHAT_USERNAME"), os.getenv("VRCHAT_PASSWORD")
    basic = "Basic " + base64.b64encode(f"{urllib.parse.quote(user)}:{urllib.parse.quote(pw)}".encode()).decode()
    headers = {"Authorization": basic, "User-Agent": UA}
    code = sys.argv[1] if len(sys.argv) > 1 else None
    async with aiohttp.ClientSession() as s:
        async with s.get(f"{API}/auth/user", headers=headers) as r:
            print("login:", r.status, (await r.json()).get("requiresTwoFactorAuth"))
            login_cookie = r.cookies.get("auth")
        if not login_cookie:
            print("login failed"); return
        if not code:
            print("Check the account email for a code, then: py _vrc_pair3.py <code>"); return

        async with s.post(f"{API}/auth/twofactorauth/emailotp/verify",
                          json={"code": code},
                          headers={"User-Agent": UA, "Content-Type": "application/json"},
                          cookies={"auth": login_cookie.value}) as r:
            print("verify:", r.status, (await r.text())[:120])
            tfa = r.cookies.get("twoFactorAuth")
            if r.status != 200 or not tfa:
                print("verify failed"); return

        print("\n=== Update .env (local AND VM) with: ===")
        print(f"VRCHAT_AUTH_COOKIE={login_cookie.value}")
        print(f"VRCHAT_TFA_COOKIE={tfa.value}")

asyncio.run(go())
