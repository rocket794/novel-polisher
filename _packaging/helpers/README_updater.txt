NOVEL POLISHER - AUTOMATIC UPDATES (one-time setup)
===================================================

This folder sets up automatic updates for the portable Novel Polisher (NovelPolisher.exe).
Your books, progress and settings are not changed.

SETUP (once)
------------
1. Close Novel Polisher if it is open (close its black window).
2. Double-click  setup_updater.bat
   It finds the Novel Polisher folder by itself (or asks you to choose the folder with NovelPolisher.exe),
   copies Updater.exe into it, and changes the Desktop shortcut "Novel Polisher" so it starts through the updater.
3. It ends with "SETUP OK". You can delete this setup folder afterwards.
   If Windows shows "Windows protected your PC" for Updater.exe: click More info, then Run anyway (only once).

EVERY DAY
---------
Double-click "Novel Polisher" on the Desktop as before.
A page opens in your browser and checks, one by one (each gets a green tick):
- Ollama: it must be installed and running. If it is missing, the page has a button to download it and carries on by itself when it is ready.
- The language model: if it is not downloaded yet, the page shows how big it is (several GB) and a Download button, then a progress bar.
- Voice files (only for the version with the Listen tab): downloaded once, about 350 MB, with a progress bar.
- Updates: when a new version is out, the page shows what is new with the buttons Install / Not now / Always install updates.
  It downloads the new program, checks it, keeps a backup, and opens Novel Polisher.
When everything is ticked the page switches to Novel Polisher by itself. The next times this takes a second.
Without internet it just starts (the update check is skipped).

GOOD TO KNOW
------------
- Old versions are kept in the "_backups" folder next to NovelPolisher.exe.
- Your own changes to prompts.json are kept when updating.
- update_settings.json (appears after the first start): "mode" can be "ask", "auto" or "off".
- updater.log shows what the updater did.
- If Novel Polisher is already open, the shortcut just opens it in the browser and does not update.
- Keep the small black window open while using Novel Polisher (closing it stops the program).
