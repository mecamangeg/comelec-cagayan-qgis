# COMELEC Cagayan QGIS

A QGIS add-on for COMELEC precinct mapping. It guides Election Officers and their staff through five steps:
- set up a workspace for a city or municipality;
- import and check the Project of Precincts (POP);
- draw precinct territories and voting centers;
- check them against the rules;
- print maps, including a one-click barangay atlas.

It works with QGIS 3.34 and later, QGIS 4 included.

## Two modes (from 1.4.0)

* **EO mode** is what every computer starts in. An Election Officer opens the kit the provincial office made for the town,
  updates it from the POP, adjusts the precinct boundaries, checks them, prints the atlas and sends the map back.
* **Full mode** has every tool: starting a town, drawing its precincts and making the kits. It needs a key file from the
  provincial office: step 1 Setup, **Install a key file...**. A provincial office that does not have one yet can ask for it
  under [Issues](../../issues).

Version 1.3.0 had no modes: every computer had every tool.

## Install

**From QGIS (recommended).** In QGIS, open **Plugins › Manage and Install Plugins › All**, search for
**COMELEC Cagayan QGIS**, then press **Install Plugin**. QGIS tells you when a newer version is out.
- **Versions still being tried out** are marked experimental. To see them, tick **Show also experimental plugins** under
  **Plugins › Manage and Install Plugins › Settings**.

**From a ZIP.**
1. Download `comelec_cagayan_qgis-<version>.zip` from this repository's
   [Releases](../../releases). Do not unzip it.
2. In QGIS, open **Plugins › Manage and Install Plugins › Install from ZIP**, choose the file, then press
   **Install Plugin**.

Installing a newer version keeps your workspaces and the boundaries you have drawn.

## Programs this add-on may start, and what leaves the computer

* **Hermes, the AI companion.** Started only on a computer where the PES office has installed it and set it up, when
  someone presses *Send to the AI* or asks in *Ask the AI*. Then the comment text, precinct numbers, voter counts and
  map pictures go to the AI service the office chose. The add-on starts Hermes directly, never through a command line.
  Without Hermes, nothing is sent anywhere and the add-on works fully: comments and questions wait in the workspace
  for the PES office.
* **Ghostscript.** Started only if it is installed, to make the PDFs of an EO kit smaller. It works on this computer,
  in its safe mode and with a time limit; nothing leaves the computer. Without it, the kit's imagery prints at a lower
  resolution.
* **Online basemaps.** The satellite or street picture under the map comes from the internet: Google Satellite by
  default; Google Hybrid, Esri World Imagery, NAMRIA Geoportal and OpenStreetMap as choices. QGIS asks that service for
  the picture tiles of the area shown or printed, as with any online map; no precinct data goes with them. Before an
  atlas is made, its check fetches one tile to see whether the internet works. Without internet the add-on works; the
  basemap is blank.
* When you press a button for it, the add-on also opens a file or folder it made (a PDF, a report) in the computer's
  own viewer, and a web link from the Guide or an AI answer in the browser.

## Licence

GPL-3.0-or-later, with two additional terms under its section 7: keep the credit, and mark a modified copy. See
[LICENSE](LICENSE).

## About this repository

This repository holds the add-on's code only. Each release is published here from the project's own repository, after
its test suites pass. Report problems under [Issues](../../issues).
