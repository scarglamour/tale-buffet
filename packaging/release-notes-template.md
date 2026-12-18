## Tale Buffet {version}

<!-- Paste the CHANGELOG section here. -->

### Download
Windows (64-bit): **{zip}**. Unzip it and run `Tale Buffet.exe`. Read `READ ME FIRST.txt`: your data is stored in your user profile, not in the app folder.
Linux and macOS: run from source (see the README).

### Checking the download
- Built by GitHub Actions from this repository's source at `{tag}`: [build log]({run_url}).
- SHA-256: `{sha256}` (also in `SHA256SUMS.txt`). In PowerShell: `Get-FileHash .\{zip}`
- VirusTotal: <!-- paste the report link before publishing -->
- Provenance (for those with the GitHub CLI): `gh attestation verify {zip} -R scarglamour/tale-buffet`

The build is not code-signed, so Windows SmartScreen may warn on first start ("More info" → "Run anyway"). A few antivirus engines flag many PyInstaller programs; see "Is the download safe?" in the README.
