# Epic Gen

Automated Epic Games account creator and promo claimer (`main.py` + `puller.py`).

## Requirements

- Python 3.10+
- Node.js (for `xal/` scripts)
- Chrome or Brave browser (if using browser-based STACK/NoneCap solver)
- Run `setup.bat` on Windows to install dependencies, or install Python packages manually (`requests`, `tls_client`, `colorama`, etc.).

## Setup

1. **Captcha Solver:**
   - For **NoneCap** (`solver/config.json`): set `"NONECAP_KEY"` to your `nc_live_...` key.
   - For **STACK** (`solver/stack_config.json`): set `"STACK_KEY"` to your `stk_...` key (and toggle `"USE_STACK"` / `"USE_NONECAP"`).
2. **Mail Provider (`mails.json`):**
   - Choose `"source"`: `"draxon"`, `"novamail"`, `"mails"`, or `"mailcow"`, and fill in the matching `api_key` / IMAP details.
   - If using `"mails"`, add mailboxes to `input/mails.txt`.
3. **Proxies:**
   - Add proxies (one per line) to `input/proxies.txt` (or set `"use_proxy": false` in `config.json`).

## Usage

Run the main generator:
```bash
python main.py
```
Or on Windows, run `start.bat`.

To pull promo links later for accounts saved in `output/available_promo.txt`:
```bash
python puller.py
```
Or run `pull.bat`.

Results are written to `output/`.
