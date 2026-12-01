# ESP32-S3 CSI firmware

These are Espressif's `csi_send` and `csi_recv` projects from
[`esp-csi/examples/get-started`](https://github.com/espressif/esp-csi/tree/8633d67152db2808f141cc1595970aa9cf406045/examples/get-started),
imported at commit `8633d67152db2808f141cc1595970aa9cf406045`
(2026-04-22). The only changes to the imported projects are the
`CONFIG_IDF_TARGET="esp32s3"` defaults in both `sdkconfig.defaults` files and
the addition of generated dependency lock files.
The example source files retain their original copyright and license notices;
the upstream repository's [Apache-2.0 license](LICENSE) is included here.

The sender broadcasts ESP-NOW packets on channel 11 at approximately 100 per
second. The receiver captures CSI and prints CSV over its UART at 921600 baud.
Both examples use HT40 and the same fixed sender MAC. Check that the selected
channel and bandwidth are permitted in your location.

## Prerequisites

- Two ESP32-S3 development boards and USB cables, including a serial connection
  to the receiver's configured UART console.
- [ESP-IDF 5.5.0](https://docs.espressif.com/projects/esp-idf/en/v5.5/esp32s3/get-started/index.html),
  installed and activated in the shell. Both projects were built with this
  version. The receiver's component manifest
  requires `esp_csi_gain_ctrl`, which the IDF Component Manager downloads
  during configuration.
- Python 3.10 or later for the host ingestor.

The examples default to `esp32s3`; `idf.py set-target esp32s3` explicitly
selects it and regenerates `sdkconfig`. Run that command when first setting up
each project, not when you need to preserve local `sdkconfig` changes. Existing
SDK configuration, an `IDF_TARGET` environment variable, or an explicit target
selection can override the default.

## Build and flash

From the repository root in an activated ESP-IDF PowerShell, replace `COMx`
with each board's actual serial port:

```powershell
Set-Location firmware\csi_send
idf.py set-target esp32s3
idf.py build
idf.py -p COMx flash

Set-Location ..\csi_recv
idf.py set-target esp32s3
idf.py build
idf.py -p COMx flash
```

Connect and power both boards. To inspect the receiver output, use a serial
terminal at 921600 baud. Close it before starting the ingestor, since only one
process can normally own the port. Then, from the repository root:

```powershell
Set-Location ingestor
python -m pip install -r requirements.txt
python main.py COMx --stats-interval 10
```

Use the receiver's port. Check that the `parsed` counter increases and inspect
the dropped-line, sequence-gap, and queue-full counters. The current CLI
discards parsed records; it does not yet save or upload them. Hardware capture
and sustained throughput still need to be verified on the actual boards.

For ESP32-S3, the receiver prints the 25-column `CSI_DATA` CSV format accepted
by the existing parser. It applies gain compensation before printing; the
values are not necessarily the unmodified CSI driver buffer. See the
[ingestor documentation](../docs/ingestor/ingestor.md) for the format and
limitations.

## Generated files

Do not commit project `build/`, `managed_components/`, `sdkconfig`, or
`sdkconfig.old`: these are generated locally and are ignored by this
repository. Keep `sdkconfig.defaults` and `main/idf_component.yml` under
version control. The included `dependencies.lock` files pin the dependencies
resolved by the verified ESP-IDF 5.5.0 build, including receiver component
`esp_csi_gain_ctrl` 0.1.5. Keep them under version control for reproducible
builds; changing ESP-IDF or component versions may regenerate them.
