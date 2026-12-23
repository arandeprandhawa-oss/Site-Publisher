# Site Publisher

A small Windows app that puts HTML pages on your GitHub Pages sites. You add the page; it makes the tab, the index card, the totals, the zoom and the upload.

Current version: **1.10**

📘 **[Illustrated guide (PDF)](Site%20Publisher%20Guide.pdf)**: every screen, with annotated screenshots and step-by-step instructions.

## Features

- **Add pages by drag and drop.** Single `.html` files, several at once, or a zip from Claude or ChatGPT.
- **Spots new pages and replacements.** It matches on file name (ignoring things like `(1)`, `- Copy`, `v2`), on card number (`Lecture 9`, `3.1-3.3`) or on what the page contains, and tells you why on the preview screen.
- **Builds the site for you.** It adds tabs in lecture or section order, writes index cards in the same style as the existing ones, recounts the totals and applies the site zoom to every page.
- **Preview before you keep anything.** Every change shows Before and After, and *Cancel, put it back* restores everything. Nothing goes online until you press **Publish**.
- **Claude or ChatGPT writes your instructions file.** Press *Make one with Claude* or *Make one with ChatGPT*: it interviews you about the course (textbook, notation, what goes on each page, which visuals and simulations you want) and writes a detailed instructions file, which comes back into Site Publisher.
- **Delete a website.** Removes it from GitHub after saving a zip of its files, and asks you to type its name first.
- **Works with Claude and ChatGPT.** It opens Claude with your instructions file attached so you can make or edit pages, sends all your pages to Claude at once, or copies the message for ChatGPT.
- **Password lock.** Pages are encrypted with AES-256 and HMAC-SHA256, using a key made from your password with PBKDF2. Visitors type the password once. The files on GitHub are locked too.
- **Images on or off.** You can hide photos on the live site, or delete them from the pages entirely.
- **Built-in editors.** There's a code editor with photos and math folded into markers, an Inspect mode that works like a browser's "Inspect element", and a card editor.
- **Quick fix.** It checks your computer, GitHub and the live site, and repairs what it can.
- **Undo last publish** and **Discard changes** if anything goes wrong.
- **Sign out** of GitHub, and **Uninstall** with one button. Both show exactly what will happen first.

## Requirements

- Windows
- Python 3.8 or newer
- Git
- GitHub CLI (`gh`)

Anything missing is offered for install the first time you run the app.

## Getting started

1. Download this repository (**Code → Download ZIP**) and unzip it.
2. Double-click **`Site Publisher.bat`**. A small black window opens; leave it open. The app then opens in your browser.
3. Optional: double-click **`Add desktop shortcut.bat`** once to get a desktop icon.

### Adding a page

1. Pick the website at the top.
2. Drag the `.html` file onto the window.
3. Check the preview, then press **Keep it**.
4. Click a card if you want to change its words.
5. Press **Publish**. The link is shown when it's live.

### Updating

Close the black window (or press **Quit**). Unzip the new version over your old Site Publisher folder, then open it again. Your `instructions` folder is left as it is.

## Project layout

```
Site Publisher.bat         Starts the app (finds Python, offers to install it)
Add desktop shortcut.bat   Puts a shortcut on the desktop
READ ME.txt                Full user guide
app/
  server.py                Local web server and GitHub publishing
  engine.py                Tabs, index cards, totals, replacement matching
  lock.py                  Password lock (encryption and unlock screen)
  ui.html                  The app's interface
  vendor/                  CodeMirror 5 (MIT licence)
```

## Where things are kept

- Your sites: `%LOCALAPPDATA%\SitePublisher` (safe to delete; they're downloaded again)
- Settings, including the site password: `%LOCALAPPDATA%\SitePublisher\settings.json`, on your computer only

The app only talks to your computer and GitHub.

## Full guide

- [`Site Publisher Guide.pdf`](Site%20Publisher%20Guide.pdf): the illustrated guide, with annotated screenshots of every feature.
- [`READ ME.txt`](READ%20ME.txt): the plain-text guide that ships with the app. It covers making pages with Claude or ChatGPT, instruction files, password details, images, selecting several pages, Inspect, the code editor and card blocks.

## Credits

The code editor is [CodeMirror 5](https://codemirror.net/5/) (MIT licence), included in `app/vendor`.

## License

Site Publisher is free and open source, released into the **public domain** under [The Unlicense](LICENSE). You can copy, change, share or sell it, for any purpose, with no conditions and no credit needed.

The one exception is CodeMirror in `app/vendor`. It is someone else's code under its own MIT licence, so keep its `codemirror-LICENSE.txt` beside it if you pass it on.
