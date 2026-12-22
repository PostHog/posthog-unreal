# PostHog Unreal SDK

PostHog SDK for Unreal Engine, currently in pre-release (`0.x`, **not ready for production use**; the C++, Blueprint, and C FFI API surface is subject to breaking changes before `1.0`).

Unreal acts as a thin host adapter over the stateful Rust SDK (`posthog::stateful::Client`), bridged through prebuilt [`posthog-rs-ffi`](https://github.com/PostHog/posthog-rs/tree/main/crates/posthog-rs-ffi) static libraries from [`PostHog/posthog-rs`](https://github.com/PostHog/posthog-rs) releases. Persisted client state is stored under `Saved/PostHogStateful` by default (namespaced per runtime/editor/PIE instance).

- **Rust owns**: identity, consent, registered/person/group properties, sessions, feature flags, remote config, disk persistence, event assembly, retry/delivery, and session replay policy/JPEG encoding/delivery.
- **Unreal owns**: `UPostHogSubsystem` game-instance lifecycle, Blueprint nodes, `PostHogAnalytics` (`IAnalyticsProvider`), engine platform context, lifecycle delegates (`Application Opened` / `Application Backgrounded`), and owning-viewport GPU readback.

## Installing (Drop-in Release ZIP)

Download `posthog-unreal-<version>.zip` from [GitHub Releases](https://github.com/PostHog/posthog-unreal/releases) (not the automatic source archive), extract the `PostHog/` folder into `<YourProject>/Plugins/PostHog/`, and rebuild your C++ project. Prebuilt Mac arm64, Linux x64, and Windows x64 static libraries are bundled — no Rust toolchain is required.

## Building from source

Requires Python 3.11+ and Unreal Engine 5.8 for editor/example builds (no Rust toolchain required).

```sh
# Download and verify the pinned prebuilt posthog-rs-ffi static library for your host target
python3 scripts/fetch-native.py

# Build the playable example project (macOS arm64)
export UE_ROOT="/Users/Shared/Epic Games/UE_5.8"
./scripts/build-example.sh
```

`scripts/fetch-native.py` downloads the pinned release archive defined in `Source/ThirdParty/PostHogRust/native-version.json`, verifies its SHA-256 checksum and `posthog.h` parity, and installs the static library under `Source/ThirdParty/PostHogRust/lib/<target>/`. Supported desktop targets in `PostHogRust.Build.cs`: `aarch64-apple-darwin`, `x86_64-pc-windows-msvc`, and `x86_64-unknown-linux-gnu`.

## Testing

### Native FFI smoke check (also run in CI)

```sh
python3 scripts/fetch-native.py
```

CI downloads the pinned prebuilt `posthog-rs-ffi` archive on Linux, macOS, and Windows, verifies `Source/ThirdParty/PostHogRust/include/posthog.h` under strict C11/C++20 flags, and links and executes a stateful C smoke test against the static library. Rust FFI unit and integration tests live in [`PostHog/posthog-rs`](https://github.com/PostHog/posthog-rs/tree/main/crates/posthog-rs-ffi).

### Unreal automation tests and example gameplay smoke (local UE 5.8)

```sh
# Run PostHog.* automation tests headlessly in Unreal Editor
"$UE_ROOT/Engine/Binaries/Mac/UnrealEditor-Cmd" \
  "$PWD/Examples/PostHogExample/PostHogExample.uproject" \
  -ExecCmds="Automation RunTests PostHog.; Quit" \
  -unattended -nop4 -nosplash -nullrhi -stdout

# Run the playable runner example smoke scenarios against Tests/mock_server.py
python3 Tests/runner_integration.py --ue-root "$UE_ROOT"
```

To run the remote and warm-cache feature-flag/replay automation tests without skipping, start `PORT=18080 python3 Tests/mock_server.py` and export `POSTHOG_TEST_HOST=http://127.0.0.1:18080` when invoking `UnrealEditor-Cmd`.

## Architecture

### Native FFI (`posthog-rs-ffi`)

Consumes prebuilt `posthog-rs-ffi` static libraries and `Source/ThirdParty/PostHogRust/include/posthog.h` from [`PostHog/posthog-rs`](https://github.com/PostHog/posthog-rs):
- Opaque handles (`PostHogStatefulConfig`, `PostHogStatefulClient`, `PostHogReplayFrame`) with `*_new` / `*_free`.
- Typed C enums and structs (`PostHogStatus`, `PostHogCaptureOutcome`, `PostHogDrainReport`, `PostHogFrameUnavailable`, `PostHogSubmitOutcome`) plus `posthog_last_error()`, `posthog_string_free()`, and `posthog_string_copy()`.
- Version and per-platform SHA-256 checksums pinned in `Source/ThirdParty/PostHogRust/native-version.json`.

### Game-instance integration (`UPostHogSubsystem`)

Configure automatic setup under **Project Settings → Plugins → PostHog**, or disable `bAutoInitialize` and call `Setup` / `SetupWithConfig` explicitly on `UPostHogSubsystem`.

- Storage defaults to `Saved/PostHogStateful` with runtime/editor/PIE namespacing.
- `OnSetupCompleted`, `OnShutdownCompleted`, and `OnFeatureFlagsChanged` dispatch on the game thread.
- Lifecycle capture defaults on and emits `Application Opened` and `Application Backgrounded` from Unreal's application/Slate delegates.
- Session replay requires explicit `StartSessionReplay()` (and server-side remote config permission) and captures unredacted pixels from the owning game viewport.

### Stateful C++ client (`FPostHogClient`)

```cpp
FPostHogConfig Config;
Config.ProjectToken = ProjectToken;
Config.StorageRoot = FPaths::ProjectSavedDir() / TEXT("PostHogStateful");
auto Init = FPostHogClient::CreateAsync(MoveTemp(Config));
// Wait/poll off the game thread, then retain FPostHogClient::FPtr:
if (auto Client = Init.Get())
{
    FPostHogProperties Properties;
    Properties.SetString(TEXT("level"), TEXT("tutorial"));
    Client->Capture(TEXT("level_started"), Properties);
}
```

### Unreal Analytics (`PostHogAnalytics`)

Enable the `AnalyticsBlueprintLibrary` plugin and set:

```ini
[Analytics]
ProviderModuleName=PostHogAnalytics
```

Call `BindAnalyticsProvider()` on `UPostHogSubsystem` after setup completes so Unreal's stock Analytics Blueprint nodes and `FAnalytics::Get().GetDefaultConfiguredProvider()` route through the subsystem's client. `SetSessionID` returns `false` because sessions are managed by the Rust SDK.

## macOS packaged games

Sandboxed macOS apps require the `com.apple.security.network.client` entitlement. Select the client template in `Config/DefaultEngine.ini` when using UE 5.8's default Shipping entitlements:

```ini
[/Script/MacTargetPlatform.XcodeProjectSettings]
ShippingSpecificMacEntitlements=(FilePath="/Game/Build/Mac/Resources/Sandbox.Client.entitlements")
```

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md).

## Releasing

Releases are semi-automated via GitHub Actions with approvals in `#approvals-client-libraries`. See [RELEASING.md](RELEASING.md).

## License

[MIT](LICENSE).
