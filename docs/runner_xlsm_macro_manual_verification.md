# Runner XLSM Manual Macro Verification

Use this checklist on a Windows machine with desktop Excel when validating macro/button behavior for a generated workbook.

## Preconditions

- Microsoft Excel with VBA macros enabled for trusted/signed workbooks.
- An assembled release bundle at `release/<version>/` containing `counter_risk_runner.xlsm` at the bundle root and `bin\counter-risk.exe`, with **no** `dist/` folder present in the bundle (so macro launch exercises the bundled executable path rather than the development fallback). For example:

```bash
python -m counter_risk.build.release \
  --version 1.2.3 \
  --output-dir release
```

Verify that `release/1.2.3/bin/counter-risk.exe` exists and `release/1.2.3/dist/` does not exist before starting Excel.

## Manual Macro/Button Check

1. Open `release/<version>/counter_risk_runner.xlsm` in Excel.
2. If prompted, click **Enable Content** so macros are active.
3. Confirm the `Runner` sheet is present and shows action controls for:
   - `Run All`
   - `Run Ex Trend`
   - `Run Trend`
   - `Dry-Run Discovery`
   - `Open Output Folder`
   - `Open Summary`
   - `Open Manifest`
   - `Open PPT Folder`
4. Open **Developer > Macros** and verify these macro names exist:
   - `RunAll_Click`
   - `RunExTrend_Click`
   - `RunTrend_Click`
   - `DryRunDiscovery_Click`
   - `OpenOutputFolder_Click`
   - `OpenSummary_Click`
   - `OpenManifest_Click`
   - `OpenPPTFolder_Click`
5. Select a valid month in cell `B3` on the `Runner` sheet.
6. Trigger each of the four CLI-invoking buttons once (`Run All`, `Run Ex Trend`, `Run Trend`, and `Dry-Run Discovery`) and verify:
   - Each button resolves and invokes `<bundle-root>\bin\counter-risk.exe` (without any `dist/` folder present).
   - Status cell `B7` transitions through launch states and ends at `Complete`.
   - Result cell `B8` reports `Success` (or the discovery `LaunchStatus` result for `Dry-Run Discovery`).
   - For the three run modes, a timestamped folder is created under `runs/`.
   - Record the invoked executable path and command status for all four buttons in the table below.

| Button | Macro | Invoked Executable Path | Command Status |
|---|---|---|---|
| `Run All` | `RunAll_Click` | _Pending Windows run (`<bundle>\bin\counter-risk.exe`)_ | _Pending Windows run_ |
| `Run Ex Trend` | `RunExTrend_Click` | _Pending Windows run (`<bundle>\bin\counter-risk.exe`)_ | _Pending Windows run_ |
| `Run Trend` | `RunTrend_Click` | _Pending Windows run (`<bundle>\bin\counter-risk.exe`)_ | _Pending Windows run_ |
| `Dry-Run Discovery` | `DryRunDiscovery_Click` | _Pending Windows run (`<bundle>\bin\counter-risk.exe`)_ | _Pending Windows run_ |
7. Trigger `Open Output Folder` and verify the run folder opens in Windows Explorer.
8. Trigger each of `Open Summary`, `Open Manifest`, and `Open PPT Folder` after a successful run and verify the target opens in Windows Explorer (or the associated viewer). If the target file or folder is missing, the macro writes an error message to result cell `B8` (`RESULT_CELL`) instead of failing silently:
   - `Open Summary` (`OpenSummary_Click`, spec `MS-OPEN-SUMMARY`) opens `DATA_QUALITY_SUMMARY.txt` from the resolved run folder.
   - `Open Manifest` (`OpenManifest_Click`, spec `MS-OPEN-MANIFEST`) opens `manifest.json` from the resolved run folder.
   - `Open PPT Folder` (`OpenPPTFolder_Click`, spec `MS-OPEN-PPT`) opens the run output folder where PPT artifacts are written.

## Version Bump Regression Check

1. Rebuild the workbook with a new pipeline version value, for example `--version 1.2.4`.
2. Repeat the full **Manual Macro/Button Check** above on the newly generated workbook.
3. Confirm the same macro names are still present and all button actions still complete successfully.
4. Record the tested versions and outcome in the PR notes or release validation log.
