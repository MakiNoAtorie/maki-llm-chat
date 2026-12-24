# llm-chat on macOS

```sh
brew install tmux
python3 mac/launcher.py --install   # puts the llm-chat command in ~/.local/bin
```

Then type `llm-chat` in any project folder, as on Windows. A new terminal window opens with the same layout.
If you use Codex, run `python3 mac/chat.py hooks --install-codex` once, then `/hooks` in Codex to trust it.

There is no second copy of the program here. These files run `../chat.py`, `../launcher.py` and `../editbox.py`, and
`port.py` stands in for the Windows parts they call (Windows Terminal, PowerShell, the console, taskkill). After a
`git pull`, changes made on Windows work here too. If one uses a Windows feature that `port.py` does not know yet, it
stops with a message that starts with `mac/port.py:`. To check after a pull:

```sh
python3 mac/test.py   # runs the Windows tests against the port, plus a launch with stand-in agents
```

## What differs from Windows

| Windows | Mac |
|---|---|
| Alt+V pastes an image | Option+V, or Ctrl+V |
| Ctrl+Up/Down: earlier messages | Ctrl+P / Ctrl+N or Option+Up/Down (macOS uses Ctrl+Up itself) |
| Shift+Enter: new line | the same; Option+Enter and Ctrl+J also work |
| Ctrl+arrows: by word | Option+arrows |
| select with the mouse to copy | the same; it is copied when you release the button. In the input box: right-click or Ctrl+C copies, as on Windows |
| closing the window ends the agents | the same; so does detaching from tmux. `/open` brings them back |

A room reopened in a new tab is a tmux window: click its number in the bottom bar.
