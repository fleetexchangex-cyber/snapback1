"""Regression tests for news alerts that were missed or wrongly sent. Run: python tests/test_news_regressions.py"""
import os, re, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import pandas as pd
import news_scan as n

now = pd.Timestamp.now(tz="UTC")
fails = []


def check(name, got, want):
    if got != want:
        fails.append(f"{name}: got {got!r}, want {want!r}")


def it(t, o, m=0):
    return {"title": t, "outlet": o, "ts": now - pd.Timedelta(minutes=m), "link": ""}


def passes(cat, t):
    """Would this headline be collected for the category at all?"""
    low = " " + t.lower() + " "
    pat = n.CATS[cat][2]
    if n.skipped(low) or not re.search(pat, low):
        return False
    if cat == "Military / conflict":
        return n.military_ok(t) and not any(r in low for r in n.REACTION)
    return True


# 1. stories about different countries must not merge through one bridging headline (2 Jan: Iran strikes muted)
cl = n.clusters([it("US strikes Cuba drone site in Havana", "Reuters", 300), it("Cuba says drones were for defense", "BBC", 200),
                 it("Did Iran supply Cuba with drones", "Al Jazeera", 100), it("US, Israel launch fresh strikes on Iran", "Reuters", 10),
                 it("Explosions hit Tehran as US and Israel strike Iran", "CNN", 5)])
check("iran separate from cuba", any(any("Iran launch" in x["title"] or "Tehran" in x["title"] for x in g) and
                                     any("Havana" in x["title"] for x in g) for g in cl), False)

# 2. escalation wording, hedges only before the action
for t, want in [("Burnham says Trump avoids risk of retaliation", False), ("Trump weighs fresh strikes on Iran", False),
                ("Trump Says Nothing Imminent on Iran Amid Worries of New Strikes", False),
                ("US, Israel launch fresh strikes on Iran", True), ("Iran retaliates with missiles on US bases", True),
                ("Iran strikes Ras Tanura refinery, vows more if attacked again", True),
                ("IRGC says it struck Saudi, UAE oil sites in 'initial response'", True),
                ("Saudi Arabia says Ras Tanura refinery attacked", True),
                ("Iran Says Will Target Gulf Oil Terminals If Ships Dock After 5pm", False),
                ("Oil prices rise on refinery outage fears", False), ("Refinery workers strike in France", False),
                ("Trump says Iran supreme leader Mojtaba Khamenei is dead", True),
                ("Israel says Iranian Supreme Leader Khamenei killed in airstrike", True),
                ("Israel believes Iran's supreme leader was killed in Mashhad strike", True),
                ("Iran says Mojtaba Khamenei is alive", False),
                ("Israeli strike kills 8 people in Mashhad", False),
                ("President signs defense bill", False)]:
    check(f"escalation: {t}", n.is_escalation(t), want)

# 3. headlines that are news must be collected; roundups and reactions must not
for cat, t, want in [("Military / conflict", "Missile slams into Tel Aviv suburb", True),
                     ("Military / conflict", "Israel hits Beirut after Hezbollah rocket fire", True),
                     ("Military / conflict", "US, Israel launch fresh strikes on Iran", True),
                     ("Military / conflict", "Cuba says drones built at bombed military site were strictly for defense", False),
                     ("Military / conflict", "Israel strikes Iran in self-defense", True),
                     ("Military / conflict", "Latest from Israel after Iran launches overnight retaliatory strikes", False),
                     ("Military / conflict", "What we know about US and Israel's latest strikes on Iran", False),
                     ("Military / conflict", "Trump Finds Uneven Support for Cuba Strike", False),
                     ("Military / conflict", "Trump says Iran supreme leader Mojtaba Khamenei is dead", True),
                     ("Military / conflict", "Israel says Iranian Supreme Leader Khamenei killed in airstrike", True),
                     ("Natural disaster / weather", "Hurricane slams Florida coast", True),
                     ("Oil supply shock", "Iran to 'ban' oil tankers from docking at Gulf and Sea of Oman terminals", True),
                     ("Oil supply shock", "Investors' dismay as OPEC+ cuts output", True)]:
    if cat in n.CATS:
        check(f"collect [{cat}]: {t}", passes(cat, t), want)

# 4. places and energy sites are recognised
check("sites", {"ras tanura", "saudi arabia"} <= n.entities("Iran strikes Saudi Arabia's Ras Tanura refinery"), True)
check("uae", "uae" in n.entities("Emirati refinery at Ruwais hit by Iranian drones"), True)

# 5. 'intel' as intelligence is not Intel the company
names = n.name_map()
check("intel spy", "INTC" in n.named_tickers(["US intel says Cuba drones were ready"], names), False)
check("intel co", "INTC" in n.named_tickers(["Intel shares jump on foundry deal"], names), True)

# 6. trusted trade press counts as an outlet
check("lloyd's list", n.OUTLETS.get("lloyd's list"), "Lloyd's List")

print("\n".join(fails) if fails else "all news regression tests passed")
sys.exit(1 if fails else 0)
