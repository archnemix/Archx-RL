# Native identifier availability and required profiles

This describes the **opt-in research collectors**, not a supported production release. OS identifiers can be missing, duplicated, virtualized, replaced or falsified. A pseudonym derived from them is linkable and is not authentication. The application must independently assess privacy, consent, platform policy and security requirements. Never print raw identifiers, derived pseudonyms or peppers in diagnostics.

| Profile signal | Windows opt-in collector | macOS opt-in collector |
|---|---|---|
| `machine_id` | unsupported | unsupported |
| `product_uuid` | SMBIOS Type 1 UUID via the RSMB firmware provider, when readable and valid | IOKit `IOPlatformUUID`, when readable and valid |
| `board_serial` | SMBIOS Type 2 serial, when readable, valid and unambiguous | unsupported; a system serial is not silently relabeled as a board serial |
| `ip` | supplied by the host, not a hardware identifier | supplied by the host, not a hardware identifier |

Microsoft documents [`GetSystemFirmwareTable`](https://learn.microsoft.com/en-us/windows/win32/api/sysinfoapi/nf-sysinfoapi-getsystemfirmwaretable), the RSMB provider and the raw SMBIOS buffer. [UWP access](https://learn.microsoft.com/en-us/windows/win32/sysinfo/access-smbios-information-from-a-universal-windows-app) requires a restricted capability; this desktop experiment is not an approved Store or UWP package. Apple's [IOKit key definitions](https://github.com/apple-oss-distributions/xnu/blob/main/iokit/IOKit/IOKitKeys.h) describe `IOPlatformUUID` as the machine UUID property. These sources establish API/property meanings, not that a particular device returns a valid value or permits a particular use. Apple [distribution/privacy requirements](https://developer.apple.com/app-store/review/guidelines/) and platform-specific permissions require separate review.

`ax_collect_capabilities()` / `core.capabilities()` returns fixed status categories, not raw values. `available` is a snapshot, not a promise that a later call will succeed. A signal can be absent, unsupported, denied, invalid, a placeholder or unreadable. The opt-in native CI test records only fixed status categories and whether a required-profile capture was available or unavailable; a successful profile's pseudonym is never logged. Hosted runner checks are evidence about those runners only, not physical devices, all OS versions, app sandboxing, Store distribution or identifier stability.

In [hosted push run 46891823573](https://github.com/archnemix/Archx-RL/actions/runs/46891823573), commit `75e2596`, the opt-in collector and required-profile binding tests passed on Windows Server 2022 x64, macOS 15 arm64 and macOS 15 Intel. The Windows runner reported UUID and board serial available; both macOS runners reported UUID available and board serial unsupported; all three reported machine ID unsupported. Required-profile capture succeeded for each available signal and returned the specific unavailable error for each unsupported signal. These are separate capability and capture calls and this is one run, not a stability guarantee. The Windows standard-user fallback harness also passed, but the per-signal required-profile observations above were from the ordinary hosted job, not a separate standard-user hardware availability survey.

## Require a signal when creating a profile

```json
{"app_id":"example", "pepper_env":"ARCHX_PEPPER", "match": {
  "mode":"threshold", "min_matches":1,
  "signals":{"product_uuid":"required"}, "require_available":true
}}
```

With `require_available: true`, C profile functions return `AX_ERR_UNAVAILABLE` and Python/Node throw `RequiredSignalUnavailable` if a required selected signal is not available. The error names the first missing signal and its fixed status, not its value. In strict mode every selected signal is required; in threshold mode optional signals may be null, including when fewer than `min_matches` are available. A host-provided IP must be supplied to `profile(ip)` / `ax_profile_with_ip`. Malformed IP input is a different invalid-argument error. The option defaults to false for compatibility: then unavailable signals remain null and comparison may be inconclusive. Older ABI-v1 cores reject the unknown option; never silently discard the configuration error.

This check is **only for profile creation**. `ax_identify` does not enforce match configuration and may return a partial or fallback pseudonym. Existing stored profiles may have missing signals; comparisons still return `inconclusive` where appropriate. A host must decide what to do on unavailability and must not treat matching, identifier presence or a fallback as proof of identity. The option does not alter the separate Python policy service.
