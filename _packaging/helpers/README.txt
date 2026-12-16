NOVEL POLISHER - PORTABLE VERSION
=================================

What you need: a Windows PC with Ollama (free). Everything else is in this folder.
Keep this whole folder together (for example C:\NovelPolisher) - do not move NovelPolisher.exe out of it.
Your books and progress are saved in the "projects" folder that appears next to NovelPolisher.exe.


ONE-TIME SETUP
--------------
1. Unzip NovelPolisher_Portable.zip to a folder, for example C:\NovelPolisher
   (do not run it from inside the zip file).
2. Double-click  setup_mom_pc.bat
   - If it says Ollama is missing, install it from https://ollama.com/download/windows
     and then run setup_mom_pc.bat again.
   - It then downloads the language model (about 14 GB, only the first time) and puts a
     "Novel Polisher" shortcut on the Desktop.
   (If the model was copied from another PC with a USB stick, setup will detect it and skip the download.)
3. The first time you open NovelPolisher.exe, Windows may show a blue
   "Windows protected your PC" box. This is normal for a new program.
   Click  "More info"  then  "Run anyway".  You only need to do this once per new .exe.


EVERY DAY
---------
1. Make sure Ollama is running (its small llama icon is in the tray near the clock; it normally starts with Windows).
2. Double-click the "Novel Polisher" shortcut on the Desktop.
   Your browser opens by itself on http://127.0.0.1:5050. There is no black window;
   Novel Polisher runs in the background and shows a small icon by the clock
   (bottom right, sometimes under the little arrow ^).
3. In the browser, add a book, then click Start / Resume. Press Start / Resume again later and it
   continues where it stopped (finished chapters are skipped).
4. When you are done, close the browser tab and quit Novel Polisher: right-click its icon
   by the clock and choose "Quit". Closing the browser tab alone does not stop it.

If the page does not open by itself, open your browser and type:  http://127.0.0.1:5050


IF SOMETHING GOES WRONG
-----------------------
- "Could not start / already open": Novel Polisher is probably already running. Starting it again just opens the page again. To stop it, right-click its icon by the clock and choose Quit.
- Model list is empty or errors: start Ollama (Start menu -> Ollama) and click the refresh button next to the model box.
- Slow or stuck: close other heavy programs (games, video) so the graphics card has free memory.


UPDATING LATER
--------------
- New settings/prompts (prompts.json):  quit Novel Polisher (icon by the clock -> Quit), replace prompts.json in this folder with
  the new one, start the program again. No other change is needed.
- New program version (NovelPolisher.exe):  quit Novel Polisher (icon by the clock -> Quit), replace NovelPolisher.exe in this folder
  with the new one. Do NOT delete the "projects" folder - it holds all your books and progress.
  (Windows may show the "Run anyway" box once for the new file.)
- Backup tip: copy the "projects" and "exports" folders now and then.
