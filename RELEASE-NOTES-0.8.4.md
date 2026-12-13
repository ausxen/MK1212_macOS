# MK1212 Mac Launcher 0.8.4

## Launcher updates

Click **Check for Updates** in the top right of the submod selector. If a newer stable version is available, **Download Update** opens the GitHub disk image in your browser. If the installer is unavailable, the launcher offers the release page. Installation remains manual.

## Workshop updates

Let Steam finish downloading before you launch. After you confirm your mod selection, the launcher checks for changed packs and refreshes the selected and core caches automatically. The first launch after upgrading can take longer because the launcher rechecks older file records. Subsequent launches reuse verified caches for unchanged combinations. Clear Cache and Rebuild Cache remain available for troubleshooting.

## Texture compatibility

The launcher compares Workshop overrides with matching textures in your local ATTILA installation. The converter supports legacy DXT1, DXT3, DXT5 and common four-channel 32-bit images. Repairs can resize images, generate missing levels for distant views, correct channel order and match compatible compression formats. The converter checks transparency before converting to DXT1. It can also match oversized vertical texture sheets to the game's dimensions when the companion material maps agree. This can reduce detail at close zoom.

Repairs are stored in the local cache. The launcher leaves Workshop files untouched and includes no game or mod assets. It verifies generated texture sizes, headers and saved repair packs before using the cache.

## Compatibility

The target remains Apple Silicon, macOS 12 or newer, and Feral ATTILA 1.6.1 build 480285.103778. The converter works with native and Rosetta Python. Campaign and battle textures were tested in game with the new converter.
