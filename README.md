# Print Butler

Print from any phone in the house to a printer that has no Wi-Fi, using an old Android phone as the go-between.

Pick a file on your phone, tap **Print**, and it comes out of the printer. Family members only need a web page and a PIN, with no app to install.

## Why I built this

Our printer has no Wi-Fi. It only works through the desktop it's plugged into, so printing anything from a phone meant:

1. Transferring the file to the desktop.
2. Walking over to the desktop.
3. Opening the file and printing it by hand.

That's a lot of effort for one page. I also had an old Samsung phone lying around doing nothing. It has Wi-Fi, uses little power and can stay on all day, so instead of replacing a printer that works, I turned the phone into a small print server.

## How it works

```mermaid
flowchart LR
    A[Family phones] -- "home Wi-Fi + PIN" --> S["Old Samsung<br/>phone_server.py"]
    B[Owner's phone] -- "Tailscale + owner code" --> S
    D["Windows desktop<br/>desktop_worker.py"] -- "checks every 3 seconds<br/>over Tailscale" --> S
    D --> P[Printer]
```

The Samsung is a letterbox. You drop files in, and the desktop checks it every 3 seconds, collects each file and prints it.

| File | Runs on | Job |
|---|---|---|
| [phone_server.py](phone_server.py) | Old Android phone, in Termux | Web page, sign-in and print queue |
| [desktop_worker.py](desktop_worker.py) | Windows PC with the printer | Collects files and prints them through SumatraPDF |

It prints PDF, JPG and PNG files up to 50 MB each.

## The thinking behind it

- **Easy for family.** They open a page, enter a PIN once and print. Anything harder and they'd go back to the old way.
- **The desktop asks, the phone never pushes.** The desktop always starts the connection, so nothing needs to be able to connect into it.
- **Don't trust the old phone.** Old phones stop getting security updates, so the desktop checks every file again before printing it.
- **Limit the damage from a bad file.** Printing runs under a separate Windows account with no admin rights and no access to personal files.
- **Keep it off the public internet.** It works over home Wi-Fi or Tailscale, a private network between your own devices. Full control works only through Tailscale.
- **Don't keep documents around.** Files are deleted from the phone once they're printed or cancelled, and after 24 hours if they never print.
- **Keep it small.** There are two Python scripts, and neither needs extra Python packages.

## What you need

- An old Android phone. I used a Samsung, so menu names may differ on other brands.
- A Windows PC connected to the printer.
- Home Wi-Fi and a Tailscale account.
- About an hour.

Addresses such as `100.x.x.x` and `192.168.x.x` below are placeholders. Use your own, and don't publish your real addresses, PIN or codes.

## Setup

### 1. Prepare the Samsung

1. Back up anything you want to keep.
2. Make sure you know its Google and Samsung passwords, then remove both accounts in **Settings > Accounts and backup**.
3. Factory reset it. Skip adding accounts, set a screen lock and connect it to your **home Wi-Fi**. Don't use a "guest" Wi-Fi, because those often stop devices from seeing each other.

Check the back is flat. If it is bulging, the battery is swollen: stop and don't use the phone.

### 2. Tailscale (the private tunnel)

1. Create a Tailscale account. Turn on two-factor login for the Google, Microsoft or other account you sign in with.
2. Install Tailscale on the Samsung, the Windows desktop, and your own phone or laptop. Family at home don't need it. Without a Google account on the Samsung, use the Android download on Tailscale's own website.
3. Sign in to the same Tailscale account on all of them.
4. In the Tailscale admin page, turn on **device approval**, and turn off **key expiry** for the Samsung and the desktop so they don't get logged out after a few months.
5. Note the Samsung's address. It looks like `100.x.x.x`.

### 3. Start the phone side

1. Install **F-Droid** from f-droid.org, then **Termux** and **Termux:Boot** from inside F-Droid. Don't use the Play Store version of Termux.
2. Connect the Samsung to a computer by USB and copy `phone_server.py` into its **Download** folder.
3. Open Termux and run these one at a time. Tap **Allow** when it asks for storage.

```
pkg update
pkg install python
termux-setup-storage
cp ~/storage/downloads/phone_server.py ~/
python ~/phone_server.py
```

4. It shows three codes. Share only the first:
   - **Family PIN:** for family. They see only their own jobs.
   - **Owner code:** for you. It gives full control and works only through Tailscale.
   - **Desktop code:** for the Windows PC in step 4.

### 4. Start the desktop side

The print program runs as a separate Windows account called `PrintButler`. You never sign in to it or switch users.

1. Install **Python** from python.org. Choose **Customize installation** and tick **Install Python for all users** and **Add Python to environment variables**.
2. Install **SumatraPDF** from sumatrapdfreader.org. In the installer's options, choose to install it **for all users**.
3. Click the Tailscale icon near the clock. In **Preferences**:
   - Turn **on** "Run unattended", so it stays connected when nobody is signed in.
   - Turn **off** "Allow incoming connections", so no Tailscale device can connect to this PC. Skip this if you use Tailscale to reach the PC remotely.
4. Put `desktop_worker.py` in your Downloads folder.
5. Search for **Command Prompt** in the Start menu, right-click it and choose **Run as administrator**. Then run this, with your own Windows user name:

```
python "C:\Users\YOUR-NAME\Downloads\desktop_worker.py" --setup
```

6. Enter the Samsung's **Tailscale** address (`100.x.x.x`) and the desktop code, then pick your printer.
7. If it offers to block another drive, such as `D:`, say **yes**. Otherwise the print account could read files there.

It ends with **It's working** if everything is connected. From then on it starts with the PC.

### 5. Print something

1. On your own phone, with Tailscale on, open `http://100.x.x.x:8631` using the Samsung's address, and enter the **owner code**.
2. The top should say **Desktop ready**.
3. Print a one-page PDF. A popup shows the file and settings. Tap **Print** to confirm, or **Go back** to change something.
4. Try **Pause all**, add another file, then cancel it.

Add the page to your home screen so it opens like an app. The browser may say "Not secure" because it can't see that Tailscale is already encrypting the connection.

#### Set up the family's phones

1. On the Samsung, open **Settings > Connections > Wi-Fi**, tap the gear beside your network and note the **IP address**, which looks like `192.168.x.x`.
2. In your router's settings, reserve that address for the Samsung so it never changes. This is often called "DHCP reservation" or "address reservation".
3. On each family phone, connect to the same Wi-Fi as the Samsung and open `http://192.168.x.x:8631` using your address.
4. Enter the PIN and add the page to the home screen. That phone stays signed in for a year.

From then on they tap the icon, choose a file and tap **Print**.

### 6. Keep the Samsung running

1. In **Settings > Apps**, set the battery option to **Unrestricted** for Termux, Termux:Boot and Tailscale.
2. In Android's VPN settings, turn on **Always-on VPN** for Tailscale. Leave **Block connections without VPN** off, or family can't reach the page.
3. In Termux, run this to start the server after a reboot:

```
mkdir -p ~/.termux/boot
printf '#!/data/data/com.termux/files/usr/bin/sh\ntermux-wake-lock\nexec python ~/phone_server.py\n' > ~/.termux/boot/print-butler
chmod +x ~/.termux/boot/print-butler
```

4. Open Termux:Boot once, restart the Samsung and unlock it. The page should come back within a couple of minutes.
5. Avoid leaving it at 100% on the charger. Use Samsung's **Protect battery** option if your phone has it, or a smart plug on a timer.

### 7. Lock it down

Do this once printing works.

1. **Never give the page a public link** (ngrok, Tailscale Funnel or router port forwarding). The server refuses normal tunnel traffic, but don't rely on that alone.
2. **Stop the Samsung from contacting your devices through Tailscale.** In the Tailscale admin page, open **Access controls**. If you have never changed the rules there, replace them with:

```
{
  "tagOwners": {"tag:printbutler": ["autogroup:admin"]},
  "grants": [
    {"src": ["autogroup:member"], "dst": ["tag:printbutler"], "ip": ["tcp:8631"]},
    {"src": ["autogroup:member"], "dst": ["autogroup:self"], "ip": ["*"]}
  ]
}
```

   Then find the Samsung under **Machines** and give it the tag `tag:printbutler`. Your devices can now open the print page, but the Samsung can't start a connection to them. If you already have your own rules, add these to them and remove any "allow everything" rule.
3. **Block the camera and mic.** Turn off **Camera access** and **Mic access** in the Samsung's quick settings panel. Don't install Termux:API.
4. **Remove Termux's storage permission** in **Settings > Apps > Termux > Permissions**. Allow it again only when copying in a new version.
5. Install any remaining Samsung updates, and add no other apps or accounts.
6. Print a test page again to check everything still works.

## Good to know

| Button or status | What it does |
|---|---|
| Pause / Resume | Holds one job, or the whole queue |
| Cancel | Removes a job and deletes its file |
| Sending to printer | Too late to cancel here. Use the printer or the Windows print queue |
| Sent to printer | Windows accepted it. It doesn't confirm that paper came out |
| Failed | Check the printer first, then tap Retry, so you don't print twice |

- Files are deleted from the Samsung once sent or cancelled. Anything unprinted is deleted after 24 hours.
- File names stay in History, up to 50, until you tap **Clear**.
- With the owner code you can see, pause and cancel all jobs. With the family PIN, people see and control only their own.
- Each family device can have 5 files in the queue and send 20 an hour.
- Files sent over home Wi-Fi are protected by your Wi-Fi password, not by Tailscale's encryption. Use Tailscale for sensitive documents.
- Five wrong PINs or codes lock that device out for 10 minutes. Twenty from everyone together lock all new sign-ins for 10 minutes.
- To change the PIN, run `python ~/phone_server.py --new-pin`, then restart the Samsung. Everyone enters the new one once. For a new owner code, use `--new-owner-code` instead.
- The `PrintButler` account can't open your Documents, Desktop or saved passwords. Other folders directly on `C:\` may still be readable, so keep private files inside your user folder.
- Keep Windows and SumatraPDF updated. That matters most for bad PDFs.
- In Windows printer properties, under **Advanced**, make sure **Keep printed documents** is off.

## Turning it off

- **Quick:** tap Pause all, or switch off the Samsung.
- **Samsung lost:** remove it on the Tailscale admin page.
- **Remove from the desktop:** run the step 4 command again with `--uninstall` instead of `--setup`.

## If something is wrong

| Problem | Check |
|---|---|
| Page won't open for you | Tailscale is on at both ends and the server is running in Termux |
| Page won't open for family | They're on the same Wi-Fi as the Samsung, not another network or mobile data, and the Samsung's address hasn't changed |
| "Desktop off, jobs will wait" | Desktop is awake, and Tailscale is connected with "Run unattended" on |
| Job fails | Open SumatraPDF and print a file by hand |
| Anything else on the desktop | In an administrator Command Prompt, run `type "%ProgramData%\PrintButler\worker.log"` |
