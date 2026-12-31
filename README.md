# STARS Keyboard

Use an iPad (or any device with a browser) as a STARS keyboard for CRC on Windows.

## Use it
1. Download `STARS-Keyboard.zip` from the Releases page. No Python needed.
2. Unzip it and run `STARS-Keyboard.exe`
3. If the firewall asks, allow it on private networks.
4. On the iPad, on the same network, open the link the app shows and enter the PIN.
5. Keep your radar client in front.

Windows may warn that the app is unsigned: **More info > Run anyway**.

## Settings
Push to talk key (set the same key in your radar client), program to send keys to,
port, PIN, held PTT time limit, and typing into any window.

The key layout is for CRC. Other programs, such as vice, may treat some keys differently.

## Build it yourself
Install Python on Windows, then run `build.bat`. The app appears in `dist`.

The PIN protects against casual access only. Use it on a network you trust.
