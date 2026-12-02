# ge-scanner

Screens the Old School RuneScape Grand Exchange every 10 minutes (on the hour, :10, :20 …) using the
OSRS Wiki real-time price API, and ranks flip candidates after the 2% GE tax.

**Live page:** https://codbadonde.github.io/ge-scanner/ · **Latest results:** [`data/candidates.md`](data/candidates.md)

- Runs on GitHub Actions (`.github/workflows/scan.yml`). Use *Actions → scan → Run workflow* for a manual scan.
- Thresholds live in [`config.json`](config.json).
- Data only: nothing here interacts with the game. Prices are a sample of
  RuneLite-reported trades and must be confirmed live before placing an offer.
- Price data: [OSRS Wiki Real-time Prices](https://oldschool.runescape.wiki/w/RuneScape:Real-time_Prices).
