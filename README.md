![IPO Status Lookup](IPO_Lookup.png)

# IPO Status Lookup

Interactive command-line tool that checks **IPO allotment status for many DP / Client IDs at once** on the
[MUFG Intime India](https://in.mpms.mufg.com/Initial_Offer/public-issues.html) registrar (formerly Link Intime).

- Pick a live IPO, tick the DP IDs to check, and see each result one by one:
  **No Record Found** (not applied) · **Applied · Not Allotted** · **Allotted** (with a congratulations message)
- Summary at the end: applied / not applied / allotted / not allotted, shares and value
- Add members from inside the app; your ticked selection is remembered
- Windows, Linux, macOS and Android (Termux) — **pure Python 3.8+, no `pip install`**

## Install & run

**Windows (PowerShell)**
```powershell
winget install Python.Python.3.13      # or install Python from python.org
winget install Git.Git
git clone https://github.com/4fnanK/IPO-status-lookup.git
cd IPO-status-lookup
python .\IPO_status-lookup.py
```

**Linux**
```bash
sudo apt install python3 git           # Fedora: sudo dnf install python3 git
git clone https://github.com/4fnanK/IPO-status-lookup.git
cd IPO-status-lookup
python3 IPO_status-lookup.py
```

**macOS**
```bash
brew install python git                # or install Python from python.org
git clone https://github.com/4fnanK/IPO-status-lookup.git
cd IPO-status-lookup
python3 IPO_status-lookup.py
```

**Android (Termux)**
```bash
pkg update && pkg install python git
git clone https://github.com/4fnanK/IPO-status-lookup.git
cd IPO-status-lookup
python IPO_status-lookup.py
```
Use the arrow keys on Termux's extra-keys row, or number keys to tick / untick.

> This repo is private: `git clone` asks for your GitHub username and a
> [personal access token](https://github.com/settings/tokens) as the password
> (or use `gh repo clone 4fnanK/IPO-status-lookup`, or download the ZIP).

## Usage

1. Select an IPO.
2. Select the DP IDs to check (your last selection is pre-ticked).
3. Press **Enter** — every account is checked, then a summary is shown.

| Key | Action |
|---|---|
| `↑` `↓` (or `j` `k`) | Move |
| `Space` | Tick / untick |
| `A` | Tick all / none |
| `N` or **[+] Add New Member** | Add a member (DP ID, then name) |
| `D` or `Delete` | Delete the highlighted member (press `Y` to confirm) |
| `Enter` | Select / start check |
| `Esc` | Back |
| `Q` | Quit |

## Members file — `dp_ids.json`

Add members from the app, or edit the file:

```json
{
  "accounts": [
    { "name": "Member 1", "dp_id": "1234567890123456", "selected": true },
    { "name": "Member 2", "dp_id": "IN30123456789012", "selected": false }
  ]
}
```

- `dp_id` — 16 digits (CDSL) or `IN` + 14 digits (NSDL)
- `selected` — ticked by default or not (updated automatically)
- A missing file is created automatically.

> `dp_ids.json` holds personal data — don't publish your filled-in copy.

## Options

```text
-f FILE, --file FILE   use another members file (default: dp_ids.json next to the script)
-d SEC,  --delay SEC   pause between accounts (default 0.5)
--no-color             plain output
--ascii                ASCII symbols only (old terminals)
```

## Disclaimer

Unofficial tool, not affiliated with MUFG Intime India. It uses the registrar's public status page,
so results are only as accurate as the registrar's data.

## License

[MIT](LICENSE)
