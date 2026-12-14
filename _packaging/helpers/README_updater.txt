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
- Normally it just opens Novel Polisher (the check takes a second; without internet it simply starts).
- When a new version is out, a small black window shows what is new and asks:
      Install version x.y.z now? [Y]es / [N]o / [A]lways
  Press Y (or Enter). It downloads the new program, checks it, keeps a backup, and opens Novel Polisher.
  A = never ask again, always install updates automatically.

GOOD TO KNOW
------------
- Old versions are kept in the "_backups" folder next to NovelPolisher.exe.
- Your own changes to prompts.json are kept when updating.
- update_settings.json (appears after the first start): "mode" can be "ask", "auto" or "off".
- updater.log shows what the updater did.
- If Novel Polisher is already open, the shortcut just opens it in the browser and does not update.
