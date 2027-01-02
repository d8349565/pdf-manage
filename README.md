<img src="app/assets/app.png" alt="ZhiXu PDF icon" width="72" align="right">

# ZhiXu PDF · 纸序 PDF

English · [简体中文](README.zh-CN.md)

**A free, open-source PDF toolbox for Windows.** Read and organize pages, annotate documents, clean scans, compare PDFs, print, and convert formats. Documents are processed locally.

**[Official download · GitHub](https://github.com/d8349565/pdf-manage/releases/latest)** · [Gitee mirror](https://gitee.com/ldzfy/pdf-manage/releases)

All features are free for individuals and businesses. No registration, subscription or activation is required. If a seller told you payment was required to use the app and you paid, contact the seller for clarification and a refund.

[User guide (中文)](docs/USAGE.md) · [Changelog (中文)](CHANGELOG.md) · [Feedback](https://github.com/d8349565/pdf-manage/issues/new/choose) · [Contributing](CONTRIBUTING.md#english) · [Brand guidelines](BRANDING.md#english) · [License](#license)

## Quick Start

For Windows x64. Neither the installer nor the portable edition requires a separate Python installation.

1. On the release page, expand **Assets**, download `ZhiXuPDF-Setup.exe`, and run the installer. Alternatively, download `ZhiXuPDF-Portable-vX.Y.Z.zip`, extract the entire archive, and run `ZhiXuPDF.exe`. The **Source code** archives are for developers and cannot be run directly.
2. Drag a PDF, OFD, or image into the window, or open it from the **File** menu, to view its pages.
3. Switch to the page organizer to reorder, rotate, or copy pages. Choose **File → Save As** to create a new PDF. Open that copy to see the saved result.

Use the home page to merge, split or compress PDFs, convert images to PDF, or run OCR. Press **Ctrl+K** to find a tool by name or shortcut. When you select multiple pages, image export, OCR, new watermarks and printing use that selection by default. You can switch to all pages before starting.

In the installed edition, open the update notice and choose **Update now** to download the installer. In **File → App settings → Updates & System**, choose GitHub or Gitee as the preferred source. The app tries the other source if needed, verifies the installer, and asks before installing. If both sources fail, retry or download the latest package from the [Gitee release page](https://gitee.com/ldzfy/pdf-manage/releases). Older installations need one manual upgrade to a version with this feature.

For the portable edition, keep `_internal` and `portable.ini` beside the executable and extract everything into a separate, writable folder. Settings, caches, and the default OCR components are stored in its own `Data` folder. Explorer context-menu tools are optional; see the [portable edition notes (中文)](docs/USAGE.md#安装版与绿色版) before moving or deleting the folder.

**Version 2.0.27 uses the [v1.6.1 OCR package](https://github.com/d8349565/pdf-manage/releases/download/v1.6.1/ZhiXuPDF-OCR-win-x64.zip). If you already have that package, no download is needed.** For a first installation or an older OCR package, install it separately to enable faster native recognition, checks for monetary amounts and character-level positioning. Open a PDF and choose **Tools → Text Recognition (OCR)**. If an older package is installed, click **Manage OCR** first. Choose **Download from GitHub** or install the local ZIP. Updating the app leaves the previous OCR package in place. [OCR setup and usage (中文)](docs/OCR.md)

This page describes the current source code. For a downloaded build, check its corresponding [release notes](https://github.com/d8349565/pdf-manage/releases).

## Interface languages

The app follows the system’s display language by default. English, Simplified Chinese, Traditional Chinese, Japanese, Korean, German, French, and Spanish are available. In **File → App settings → General**, choose **Interface language** and click **Save and apply**. The language changes on the next launch. Unsupported system languages use English. Some advanced tools and error messages may still appear in English or Simplified Chinese.

Translations are stored in shared text catalogues with checks for new messages and formatting placeholders. See [translation maintenance (中文)](docs/LOCALIZATION.md) to contribute or keep translations in sync with interface changes.

## Features

[![ZhiXu PDF feature map: reading, page organization, review and extraction, experimental PDF comparison, scanning and OCR, conversion, printing, and document tools](docs/images/feature-map-en.svg)](docs/images/feature-map-en.svg)

<details>
<summary>View the feature list in English</summary>

| Task | What you can do |
| --- | --- |
| Reading | Open PDF and OFD files in tabs, resume recent documents, and switch between one-, two-, and four-page layouts. Search, navigate bookmarks, open and save PDF attachments, adjust reading colors, or use full-screen and borderless modes. |
| Page organization | Merge files or open tabs. Split, extract, insert, reorder, copy and paste pages. Crop or split multiple pages, fine-tune cuts per page, split into a custom grid and resize paper |
| Name and split | Match a rule to each document, review field boxes and save named PDFs together. Automatic rotation requires an OCR package that detects page orientation. [Guide in Chinese](docs/OCR.md#识别命名并拆分) |
| Review and extraction | Highlight, add sticky notes, draw ink and shapes; insert text boxes and images; correct single-line text and styles; obscure areas, share annotated images, and extract page regions |
| PDF translation | Translate the current page, selected text, or a boxed region. Read side by side or in the page, and use the offline OCR package for scanned text. |
| PDF comparison (experimental) | Compare two saved PDFs, inspect text changes, and jump to the original pages; optionally check layout and graphics, with offline OCR available for scanned pages |
| Scanning | Clean backgrounds, reduce print showing through from the other side, crop paper, straighten pages, deskew scans, and remove colored handwriting. Install offline OCR to search, copy text, and export editable documents |
| Conversion | Convert Word, images, and Markdown to PDF; export PDF to Word, Excel, TXT, and images |
| Printing | Start a batch from the File menu or File Explorer. Add or drop more PDFs into the queue and apply one set of print settings. Choose a custom scale, multiple pages per side, grayscale, automatic or manual duplex, and odd or even pages. Print folded booklets with left or right binding and separate front/back passes. Open printer properties to set the tray and paper type |
| Document tools | Compress PDFs and images; manage passwords and permissions; inspect signatures and protection; add page numbers, headers and footers with custom fonts and colors, text/image watermarks (multi-line, with alignment and line spacing), single-page and multi-page stamps, and cross-page stamps |

</details>

See the [user guide (中文)](docs/USAGE.md) for entry points, shortcuts, and limitations.

The current source shows a tab close button even for a single PDF and returns to the home screen when it is closed. Press Esc to cancel a review tool, or hold Shift in the ellipse tool to draw a circle.

## Common Workflows

- **Customize the toolbar** — Open **View → Customize toolbar**, clear the buttons you rarely use, then choose **Save and apply**. Return here to show them again or restore defaults.
- **My workflows** (current source). Each saved workflow has a named button on the right side of Home. Six workflows fit at once even at the minimum window size. Drop PDFs on the named button to run it and save copies immediately. Use Tools → My workflows to choose a workflow or OCR configuration for the current file. The separate editor lets you arrange steps and preview samples without saving copies. The local editor requires Microsoft Edge WebView2 Runtime. Scanned documents require the offline OCR component. See the [workflow guide in Chinese](docs/USAGE.md#我的工作流).

- **Merge open PDFs:** Use the merge-open-files command in the **Page** menu, select documents, arrange their order, and save the merged result. Unsaved page and annotation edits in the selected tabs are included; the original files and tabs are retained. The current source also offers a toolbar shortcut.
- **Interleave two PDFs** from the **Page** menu to combine pages in A1, B1, A2, B2 order. Move B to the top to start with B. Any remaining pages follow at the end.
- **Compare document revisions:** Choose **Tools → Compare Two PDFs (Experimental)…**, select or drop the old and new files, and inspect each difference against the original page. Save tab edits first for them to participate in the comparison. [Comparison guide (中文)](docs/PDFCOMPARE.md)
- **Zoom and layout** — Click the fit button to switch between **Fit width** and **Fit page**. New documents remember this choice even after a restart. Double-click the zoom percentage to reset to 100%. Choose one, two, or four pages from **Page layout**. All three buttons appear when the maximized window has enough room. [Reading layouts (中文)](docs/USAGE.md#阅读布局)
- **Read aloud** (current source and preview) — Click the speaker icon to start reading or select a passage first. Linxi, Suqing and Luchuan read Chinese and English offline without a separate voice pack. Linxi is the default at 1.1× with the original pitch. Right-click the speaker to switch voices. You can also change the speed, resume listening or set a sleep timer. If a built-in voice is unavailable, the app tries a local Windows voice. [Reading controls and upgrade notes (中文)](docs/USAGE.md#朗读)
  After an upgrade, the app asks whether to remove a verified legacy voice pack. Keeping it is the default. Removing it leaves the built-in voices available.
- **Page thumbnails** — Hold Ctrl and scroll over the left sidebar to resize thumbnails. Zoom out or widen the sidebar to see several pages side by side while reading.
- **Full-screen reading** — Press F11. The toolbar at the top center hides automatically. Pause the pointer at the top edge to bring it back, then choose a layout or click the rightmost icon to exit. You can also press Esc or F11 to exit. [Full-screen controls (中文)](docs/USAGE.md#全屏与大纲侧栏)
- **Add text** — Select **Page text box** in the review toolbar and click the page. New boxes remember the last confirmed font, size, and color. The transparent editor follows your reading colors. Saved and printed text keeps its original color. [Page text boxes (中文)](docs/USAGE.md#页面文本框)
- **PDF to Excel** — Open **Convert → PDF to Excel** or use the tools panel on the right.
- **Right-click selected text** — Choose a highlight color, underline the text, add a sticky note, or find it in the document. Choose **Copy as one paragraph** to remove line breaks when pasting into Word. The selection toolbar is off by default. Turn it on from the selection menu or **View**. [Selection menu (中文)](docs/USAGE.md#选区右键菜单)
- **Translate a PDF** — Configure a service in **File → App settings → Translation settings**, then open **View → Translation panel**. Translation buttons appear on the main toolbar and, if enabled, on the selection toolbar. Online translation sends the requested text to the service you select. [Translation controls (中文)](docs/USAGE.md#翻译按钮)
  - For a model on this computer, select **OpenAI-compatible**. For example, if LM Studio uses port 1234, enter `http://127.0.0.1:1234/v1` and the model name. Leave the API key blank unless authentication is enabled.
  - To reuse a key after restarting, select **Save in Windows Credential Manager for next time** and save your settings. Otherwise the key lasts only for this session. HTTP connections to private network IPs support keyless access only. Use HTTPS to send a key to another computer.
- To **export a tall image**, open **PDF to images**, choose **Combine into one tall image**, and select pages to stack at the same width. Save edits to the selected pages before exporting.
- **Remove colored handwriting from worksheets:** From **Tools → Remove colored handwriting…**, select red, blue, or a sampled color, mark content to protect, review the preview, and save a cleaned copy. No OCR package is required. [Instructions and limitations (中文)](docs/USAGE.md#去除彩色笔迹)
- **Extract parts of pages:** Press **Ctrl+Shift+R** to open **Edit → Extract regions…** and draw boxes or use existing rectangle annotations or page margins. With A4 output, drag each region into position in the thumbnail or enlarged preview. Save a copy or confirm **Overwrite current PDF**. You can also put each region on a separate page and choose whether to open a saved copy. Steps 8 and 9 of the in-app guide show how to arrange and save both sides of an ID on one sheet.
- **Adjust reading and app preferences:** Choose **View → Reading layout and fit** or **View → Reading colors**. In **File → App settings**, choose **Shortcuts** to open the shortcut manager, **Storage management** to change file locations, or **Updates & System** for Explorer context-menu tools. In **Saving & Backup**, choose whether the first save creates a new file (the default) or overwrites the source. After saving a copy, subsequent saves continue using that copy.

Enable the Explorer context-menu tools during installation to open, merge, split, or batch print PDFs, combine images into a PDF, compress images, or convert Word/Markdown to PDF directly from Explorer. On Windows 11, these commands may appear under **Show more options**. Enable them inside the app when using the portable edition. [Explorer integration (中文)](docs/USAGE.md#安装与快捷入口)

The home page and the question mark menu both offer the quick start guide, feature overview and acknowledgments. The first launch takes you directly to the home page or the requested document. Contributors appear in random order, with equal recognition.

## Video Demo

This 75-second demo was recorded with v0.7.5. It shows page organization, offline OCR, PDF-table export to Excel, and annotated-image sharing. Some screens differ from the current app; see the features above and the changelog for later changes.

https://github.com/user-attachments/assets/d4ac3a3d-a558-4e45-b97b-4613ed64aed1

[Download the 4K original (75 seconds)](https://github.com/d8349565/pdf-manage/releases/download/v0.7.5/zhixu-pdf-promo-75s-4k.mp4)

## Before You Use It

- **Engineering drawings:** Reading, page organization, and annotations are supported. In-place text correction requires actual, visible, single-line horizontal text. Scanned images, outlined text, vertical or angled text, and CAD lines or dimension objects cannot be edited directly. OCR does not reconstruct an editable CAD file. [Editing limits (中文)](docs/USAGE.md#工程图纸-pdf-的编辑范围)
- **Saving and originals:** Page edits support undo. Save your work to keep it between sessions. Edits to PDFs with recognized digital signatures are first saved to a copy that keeps the signature appearance. The signed original remains available separately.
- **OCR and Word.** PDF-to-Word defaults to automatic layout and works without Word. Under **More options → Preserve original layout**, turn on **Enhance scanned layout** to recover missing image text and fillable tables in mixed PDFs. Install the offline recognition components when the PDF needs OCR. Check recognized amounts, identifiers, and page references in the result. Handwriting and complex layouts may require review. Word reflow and Word-to-PDF require locally installed Microsoft Word. PDF import requires Word 2013 or later.
- **Comparison results:** PDF comparison is experimental. Review complex reflows, repeated clauses, and low-quality scans individually. Finding no differences does not prove that two documents are identical.
- **Colored-handwriting removal:** Intended for black text on white paper. Protect body text or stamps that share the selected color. Content hidden by opaque ink may not be recoverable. When an existing OCR layer is retained, erased answers may remain searchable and copyable. This tool is unsuitable for secure redaction.
- **Batch cropping** keeps the text layer and hides content outside the frame. Do not use it to redact sensitive information. Strong show-through removal in black-and-white scan enhancement can fade light text or pencil marks. Compare the preview with the original first.
- **Page processing:** Scan enhancement creates image pages without the original text layer and currently does not directly process pages containing annotations, links, or forms. Scan deskewing preserves the original images and text layer, while skipping pages with annotations, stamps, or forms. Splitting pages and extracting regions preserve only the appearance of annotations and forms; they can no longer be edited or filled, and links are no longer clickable. Select output protection again for encrypted sources. Try a few sheets before printing an entire booklet with manual duplex.
- **Watermarks and protection:** Only watermarks added by ZhiXu PDF can be managed. Stamps and cross-page stamps are images and do not provide digital signing or signature verification. Print and copy restrictions on PDFs that open without a password depend on the reader honoring them. Digitally signed OFD and some complex OFD files are unsupported; see [OFD compatibility (中文)](docs/USAGE.md#ofd-发票与回单).
- **Sensitive content:** Pixelated or blurred content may remain recognizable. Use a solid fill for sensitive areas and separately inspect other pages, attachments, and document metadata for the same information.

Documents are processed on your computer. Update checks require an internet connection and do not send document contents or file paths. Automatic checks are on by default. To see what an update check sends or to turn off automatic checks, go to **File → App settings → Updates & System**. Recent-reading history stays on your computer and can be removed or cleared from the **File** menu. It does not store opening passwords or unsaved edits.

## Troubleshooting

- **The portable edition will not start:** Extract the entire archive and keep `_internal` beside the EXE. Do not copy only `ZhiXuPDF.exe` or run it directly inside the ZIP.
- **OCR or Word is missing.** Import the separate offline recognition components to recognize scanned text. Word-to-PDF and Word reflow require locally installed Word. Automatic layout and Preserve original layout can generate Word files independently.
- **Downloads are slow:** Use the [Gitee release page](https://gitee.com/ldzfy/pdf-manage/releases) to download the latest package. Exit the app before installing an update. Extract portable updates into a new folder.

## Feedback and Documentation

Search [existing issues](https://github.com/d8349565/pdf-manage/issues) or [report a bug, request a feature or suggest a usability improvement](https://github.com/d8349565/pdf-manage/issues/new/choose). Keep business documents and screenshots containing personal details out of public issues. The [contribution guide](CONTRIBUTING.md#english) explains how I prioritize requests.

The detailed guides are currently in Chinese: [User guide](docs/USAGE.md) · [OCR](docs/OCR.md) · [Compression](docs/COMPRESSION.md) · [PDF comparison](docs/PDFCOMPARE.md).

## A note from the developer

I build and maintain ZhiXu PDF on my own. It helps when you tell me where you got stuck or recommend the app to a friend.

Choose **Support the developer** at the bottom of the home page or in the question mark menu to read my note, see the project's history and find the acknowledgments. You can also press **Ctrl+K** and search for “Support the developer”. Donations are optional. They have no effect on access to features and do not buy a license or priority support.

## Run from Source and Contribute

Use Windows x64 and 64-bit Python; Python 3.12 is recommended. From the repository root:

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe -m app
```

The ZhiXu PDF home screen should open. Choose the open-file action to begin. Installing dependencies for the first time requires an internet connection; the OCR package is still installed separately.

To use the built-in voices from source, set up Rust and pefile as described in the [build guide (中文)](docs/DEVELOPMENT.md#构建), then run `.venv\Scripts\python.exe packaging/build_mili.py`. The preview build already includes the speech worker.

See the [development guide (中文)](docs/DEVELOPMENT.md) for building and checks, and the [repository maintenance guide (中文)](docs/REPOSITORY.md) for contribution scope. Issues and pull requests for fixes, documentation, and features are welcome. Keep real business documents, passwords, and personal settings out of public submissions.

## License

The project's own code in this tree and in releases after v1.6.4 is licensed under the [GNU AGPL, version 3 only](LICENSE) (`AGPL-3.0-only`). See the [project notice](packaging/licenses/PROJECT.txt). Code already released under MIT through v1.6.4 retains its [original MIT grant](packaging/licenses/MIT.txt). Third-party components retain their own licenses and copyrights, including PyMuPDF / MuPDF (AGPL-3.0) and PyQt6 (GPL-3.0).

Using the app does not require you to share your PDFs or business data. If you distribute copies, for a fee or for free, keep the required notices and provide recipients with matching corresponding source and build materials under the applicable licenses. Mark and date your changes when distributing a modified version and license the covered work as a whole under the AGPL. If your modified version supports remote interaction over a network, prominently offer those users free access to its corresponding source as required by section 13.

Sharing, reviews and forks are welcome. Follow the [brand guidelines](BRANDING.md#english) to distinguish modified builds from official releases. If you cannot meet the applicable license terms, obtain alternative permissions from the relevant rights holders.

New builds include full license texts, upstream notices, and `SOURCES.txt`, which records actual dependency versions and source locations, under `_internal/licenses/`. Older packages missing these materials must be rebuilt; updating source documentation does not repair existing release assets. Download the matching application's **Source code** from the same-version [release page](https://github.com/d8349565/pdf-manage/releases); build instructions are in the [development guide (中文)](docs/DEVELOPMENT.md). See the [third-party licensing and distribution notes](packaging/licenses/THIRD-PARTY.txt) for more information.

### Acknowledgments

ZhiXu PDF builds on these open-source projects:

- [PyMuPDF](https://github.com/pymupdf/PyMuPDF) (AGPL-3.0) — PDF parsing, rendering, page organization, and encryption
- [PyQt6](https://www.riverbankcomputing.com/software/pyqt/) (GPL-3.0) — desktop interface and system printing
- [openpyxl](https://foss.heptapod.net/openpyxl/openpyxl) (MIT) — Excel export
- [Python-Markdown](https://github.com/Python-Markdown/markdown) (BSD-3-Clause) — Markdown layout and PDF conversion
- [pywin32](https://github.com/mhammond/pywin32) (PSF) — Explorer integration and native Windows interaction
- [RapidOCR](https://github.com/RapidAI/RapidOCR) (Apache-2.0) — optional offline OCR
- [mili-tts](https://github.com/kevinzhow/mili-tts) and [its models](https://huggingface.co/kevinzhow/mili-tts) (Apache-2.0) — bilingual speech, context-sensitive Chinese pronunciation and the Linxi, Suqing and Luchuan voices. Thanks to Kevin Zhou and the project contributors.
- [chibi_tts_flutter](https://github.com/kevinzhow/chibi_tts_flutter) (Apache-2.0) — Rust speech synthesis components. The [third-party notices](packaging/licenses/THIRD-PARTY.txt) list the runtime and pronunciation dictionaries.
