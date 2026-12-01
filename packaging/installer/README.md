# Windows installer build and evidence

The per-user Inno script requires an empty canonical directory on a fixed local drive for a fresh install. It rejects legacy or incomplete Workbench registration and lower public versions. Keep any independently verified recovery materials outside the installation directory. Follow the owner-approved migration procedure for an existing legacy installation.

## Compiler preparation

`toolchain.json` identifies the pinned vendor acquisition. Independently verify its original digest and Authenticode publisher. Extract its payload in an approved disposable environment. Preserve the original package, detached vendor signatures and the extraction record. Verify the vendor signatures on compiler and engine components using the keys published for the exact release. Record the full extracted compiler directory, including language, compression, engine and licence files.

Use the inventory script to verify the exact tree without invoking the compiler.

```powershell
python -B scripts/inventory_inno_inputs.py <official-installer> <extracted-app-directory> <new-inventory-json>
```

The inventory identifies the exact compiler inputs. Keep the operator record, workstation identifiers, compiler acquisition paths and purchase records outside the repository. The build script checks the approved operator scope, acquisition digest, extracted input hashes and publisher before launching the compiler. Private workstation approval is limited to that workstation and scope.

Inno 6.7.4's tagged licence grants use subject to its terms. The vendor's FAQ describes the purchase request and timing for production use. Its commercial purchase terms supplement the base licence for customers. Separate authorisation and review apply to publishing, future compiler CI or expenditure. [Tagged licence](https://github.com/jrsoftware/issrc/blob/is-6_7_4/license.txt) · [Vendor FAQ](https://jrsoftware.org/inno-setup/purchase) · [Purchase terms](https://jrsoftware.org/inno-setup/purchase/terms)

## Private candidate build

Start from a fresh output directory for the clean, committed source. Build the portable first. Build the installer from that sealed payload and run the release sealer with the installer required.

```powershell
python -B scripts/build_release.py --run-id private-build
python -B scripts/build_installer.py <candidate-directory>/LocalAIWorkbench --operator-record <private-record>
python -B scripts/seal_release_evidence.py <candidate-directory> --require-installer
```

The final manifest and checksum ledger cover Setup.exe, its build receipt and the portable output. Compilation does not exercise the installation or generated uninstaller. On a disposable Windows system, record the uninstaller's byte hash, version and origin before testing removal, repair and rollback. Verify signing, notices and native qualification separately before distribution. [Official Inno downloads](https://jrsoftware.org/inno-setup/downloads).
