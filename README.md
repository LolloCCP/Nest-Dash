# Nest-Dash

Turn a Google Nest Hub into a live touch dashboard for your Windows PC. No custom firmware, no unlocking: the Hub stays stock and simply shows a web page that your PC serves and casts to it.

![Home screen](docs/home.png)

## What it does

- **Media**: cover art, progress and controls for whatever Windows is playing. The background takes its colours from the cover.
- **Apps**: a stream-deck-style launcher. Tap to start an app, tap again to minimize it, once more to bring it back.
- **Macros**: buttons that press keys, click, scroll or type on the PC: once, on / off, or while pressed.
- **Second screen**: shows one of your PC's monitors, live.
- **Speaker**: plays the PC's sound on the Hub.
- **PC**: CPU, GPU, RAM, VRAM, network, temperatures, busiest programs, free disk space.
- **Notifications**: from Windows, Phone Link and [KDE Connect](https://kdeconnect.kde.org), with a sound. Delete one with ×, or open the page and tap **Clear all**. Only those from KDE Connect are also removed from your phone.
- **Weather**: now, with graphs of the next 24 hours and 7 days ([Open-Meteo](https://open-meteo.com), no account needed).
- **Server**: whether the services on one machine of yours are up, and how fast they answer.
- **Claude**: what [Claude Code](https://claude.com/claude-code) is doing (optional).

Tap a tile to open its full page.

| Media page | Weather page |
|---|---|
| ![Media page](docs/media.png) | ![Weather page](docs/weather.png) |

### Your own layout

Open the settings (sliders button, or hold the home screen for a second) and choose **Choose and arrange**. Drag in only the elements you want, move them, and pull a corner to resize. Everything snaps to a 12 x 8 grid.

![Layout editor](docs/editor.png)

### Macros

![Macro editor](docs/macros.png)

Drag the Macros tile in from the layout editor, or use **Open** in the settings. Every button is one grid cell. Tap **+** and then what it should do, in order: key combinations, mouse clicks, scrolling and moves, text, waits. A keybind is a macro with one step. Changes save by themselves.

The **Repeat** tab makes it repeat, on / off or while pressed. Only one macro repeats at a time, and it stops if the PC hears nothing from the Hub for a few seconds. To change, rename or delete a macro, tap the pencil and then its button.

Keys go to the window in front. Windows ignores them while a program running as admin is in front.

### Second screen and speaker

- **Second screen** (monitor button) is view only. Hold it for a second to go back. It shows your smallest monitor, or one that is not the main one if they are equal. For extra desktop space, add a 1024 x 600 virtual monitor with [Virtual Display Driver](https://github.com/VirtualDrivers/Virtual-Display-Driver): the dashboard turns it on only while the page is open.
- **Speaker**: the Hub plays what Windows sends to the output named in `SPEAKERS` in `hub.py`, by default `Realtek Digital Output`, an optical port with nothing plugged in. Choose that output in Windows, for everything or per app.

### CPU temperature

The graphics card and SSD temperatures just work. The CPU's sensor answers only to admins: with [Fan Control](https://getfancontrol.com) installed, run `powershell -ExecutionPolicy Bypass -File cpu_temp.ps1 -Install` once. To remove it, delete the scheduled task `HubCpuTemp` and the folder of that name in Program Files.

The settings also cover colours, 12/24 h clock, night dimming, hiding notification text and timers.

## What you need

- A Google Nest Hub, already set up in the Google Home app. Tested on the **1st gen**. The 2nd gen should work too, but has not been tested.
- A PC with Windows 10 or 11 that stays on while you use the dashboard. Tested on Windows 11.
- [Python](https://www.python.org/downloads/) 3.10 or newer. Tested with 3.14.
- The PC and the Hub on the same network. The PC's own mobile hotspot works too.

## Setup

**1. Download and install**

```
git clone https://github.com/LolloCCP/Nest-Dash.git
cd Nest-Dash
python -m pip install -r requirements.txt
copy config.example.json config.json
```

**2. Find the Hub's IP address**

In the Google Home app, open the Hub, then its settings and device information. Reserve that address for the Hub in your router. If you can't (Windows' mobile hotspot has no reservations), also note its MAC address: the dashboard then follows the Hub to its new address.

**3. Fill in `config.json`**

| Key | Meaning |
|---|---|
| `hub_ip` | The Hub's IP address. Only this address can open the dashboard. |
| `hub_mac` | Optional. The Hub's MAC address, like `7c-d9-5c-00-00-00`. The dashboard looks up the Hub's current IP by it. |
| `hotspot` | Optional. `true` if the Hub is on this PC's mobile hotspot: the dashboard turns the hotspot on at start and whenever Windows turns it off. |
| `city` | City for the weather. Use `""` to turn the weather off. |
| `server_host` | Address of a machine to watch. |
| `services` | `["name", port]` pairs to check on that machine. Use `[]` for none. |

**4. Let the Hub through the Windows firewall**

Run this once in PowerShell **as administrator**, with your Hub's address:

```powershell
New-NetFirewallRule -DisplayName "Nest-Dash" -Direction Inbound -Protocol TCP -LocalPort 8766 -RemoteAddress 192.168.1.50 -Action Allow
```

**5. Start it**

```
python dashboard.py
```

The dashboard appears on the Hub within about 30 seconds. If the Hub is playing something, it waits; a paused app is replaced right away. Windows may ask to let the app read notifications.

### Add your apps

Create a folder called `apps` next to `dashboard.py` and put shortcuts in it. Every file becomes a button with its own icon, in alphabetical order. Game links (`.url`) and `.bat` files work too, but can only be started, not minimized.

### Start with Windows

Press Win+R and open `shell:startup`. Create a shortcut there with this target, using your own paths (a Task Scheduler task "At log on" with the same command starts it sooner):

```
"C:\Path\to\pythonw.exe" "C:\Path\to\Nest-Dash\dashboard.py"
```

`pythonw.exe` is next to `python.exe` and runs without a window. Messages then go to `dashboard.log`.

### Claude Code (optional)

Add this to `~/.claude/settings.json`, with your own path:

```json
{
  "hooks": {
    "UserPromptSubmit": [{ "hooks": [{ "type": "command", "command": "python \"C:/Path/to/Nest-Dash/claude_hook.py\"", "timeout": 5 }] }],
    "PreToolUse": [{ "hooks": [{ "type": "command", "command": "python \"C:/Path/to/Nest-Dash/claude_hook.py\"", "timeout": 5 }] }],
    "Notification": [{ "hooks": [{ "type": "command", "command": "python \"C:/Path/to/Nest-Dash/claude_hook.py\"", "timeout": 5 }] }],
    "Stop": [{ "hooks": [{ "type": "command", "command": "python \"C:/Path/to/Nest-Dash/claude_hook.py\"", "timeout": 5 }] }]
  }
}
```

The Hub shows Claude's status and has no approve button. A macro that presses Enter can still answer a prompt that is in front.

## Using it next to Google's own screen

Google does not allow third-party tabs on the Hub, so the two take turns:

- The **house button** gives the screen back to Google for 10 minutes (you can change this in the settings).
- To return sooner, press a **volume button** on the back of the Hub.
- If you play something else on the Hub, the dashboard leaves it alone and returns when the Hub is idle.

## How it works

`dashboard.py` collects the data. `hub.py` serves `hub.html` on port 8766 and uses [PyChromecast](https://github.com/home-assistant-libs/pychromecast) to open it on the Hub through DashCast, a third-party cast app. It checks every 20 seconds that the page is still up and casts it again if not. The page asks the PC for new data once a second.

## Security

- The page is plain HTTP and is served only to the IP address in `hub_ip`. A device that takes over that address could type on your PC through macros. Use it on a network you trust, and do not forward port 8766 to the internet.
- Anyone who can touch the Hub can read your notifications, control your media, start the apps in `apps`, and run or create macros, which can type anything on your PC. You can hide notification text on the home screen in the settings.

## Problems

| Problem | Try |
|---|---|
| `the Hub did not open http://...` | The firewall rule from step 4, with the right address. |
| `Failed to execute start app` | Finish setting up the Hub in the Google Home app, then restart it. |
| "PC offline" on the Hub | `dashboard.py` is not running, or the PC is asleep. |
| No notifications | Allow access in Windows Settings > Privacy & security > Notifications. |
| Layout is a mess | **Default** in the layout editor, or delete `hub_settings.json`. |

Run the tests with `python test_hub.py`.

## License

[MIT](LICENSE). Not affiliated with Google or Anthropic.
