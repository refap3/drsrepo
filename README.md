# DRS test downloader

Pick Ö1 shows of the last 30 days in the browser and save them as MP3, or follow shows of the next 4 weeks.
Files come directly from ORF, so nothing is recorded and several shows can be saved at once.

## Start

Double-click `Start DRS Downloader.command`, or run `python3 drs_downloader.py`.
A page opens at http://127.0.0.1:8020. It can only be reached from this computer, unless you switch on network access.
Stop with Ctrl+C in the Terminal window.
Starting it again by hand works too: it stops an older version that is still running, and asks first if that one is busy.

Options: `--folder PATH` (default `~/Music/DRS-Test`), `--port NUMBER`, `--no-browser`.

## Install and update

```
git clone --single-branch -b downloader https://github.com/refap3/drsrepo.git drs-downloader
```

Needs Python 3.9 or newer and git. In such a clone the program looks for a new version every 10 minutes and fetches it.
Whenever its files change, it restarts by itself, but only after running downloads and recordings are finished.
If you change files in the clone by hand, updates stop until you undo that.

To move to another computer, also copy the target folder. It holds the downloads, the followed shows and the exclude list.
Quit the program on the old computer, or both download the same shows.

## Network access

Off by default. On the computer that runs the program, open "Settings", enter the addresses that may connect and switch it on.
The page has no login of its own, so keep the list short, and put a login such as Cloudflare Access in front of a public name.
The setting is kept in `drs-network.json` in the target folder and can only be changed on that computer.
If a computer is refused, "Settings" shows its address and offers to allow it.

## Playing

"Saved" lists everything the program has saved, with "Play" and "Download to this device". Tick one or more shows, or "Select all", to delete them; it asks once. A deleted show is not fetched again by itself; while ORF still has it, you can tick it again. This also works on a phone, once "Network access" lets it in.
With Tailscale, allow the phone's own Tailscale address, or `100.64.0.0/10` for all your Tailscale devices, and open `http://` + the computer's Tailscale address + `:8020`.
The player has speed, jump buttons and, where the browser knows a device, "Cast" or "AirPlay".
A phone may tell the cast device to fetch the file itself. Such a device can't pass a login such as Cloudflare Access and is not in your Tailscale network.
Only MP3 files that the program saved in the target folder are sent out.

## Files

| Button | Saved as |
| --- | --- |
| Download selected | `2026/12/30-Radiogeschichten_ Title.mp3`; the time is added if the name is taken |
| Whole day to CLONE | `CLONE/2026/12/30-1105-Radiogeschichten_ Title.mp3`, including excluded shows |

- Folders and names follow the archive that drsMOBILE reads. It shows `_ ` as `: `.
- The date is the calendar date in Austria. ORF's day runs until about 6:00, so shows after midnight get the next date.
- Each file is checked against ORF's stated length. Incomplete ones are tried 3 times, then marked as failed.
- `drs-downloads.json` in the target folder lists what was saved, with both lengths.

## Copy to a Windows share

Off by default, and meant for the Docker version, whose installer asks for it. Every finished download or recording is then also copied to a shared folder.

- Needs `smbclient`, and two environment variables: `DRS_SHARE`, such as `//192.168.1.5/DRSdownloads` or `//192.168.1.5/DRSdownloads/Folder`, and `DRS_SHARE_LOGIN`, a file with the lines `username=`, `password=` and `domain=`.
- Folders and names are the same as here. A file that is already on the share is never overwritten; the new one gets the time in its name.
- A file shows up there as `.mp3` only when it is complete. Until then it ends in `.part`.
- If the server is off, files wait and are copied later, also after a restart. "Saved" shows what is not there yet and why.
- The file here stays, and deleting it here leaves the copy alone. Shows saved before the share was switched on are not copied.
- `python3 drs_downloader.py --check-share` tells whether the share can be written to.

## Speed

ORF sends each file at about 10 times playing speed, so a 30-minute show takes about 3 minutes.
The program downloads 4 shows at once, and each keeps that speed.

## Following shows

- **Follow series** saves every episode that ends after you click. Variants count too: "Spielräume" includes "Spielräume Spezial".
  If a series airs at several times, such as a late repeat, switch single times off under "Following".
- **Tick a show that has not aired yet** to save just that one. Untick it to leave it out, also when you follow its series.
  It is still found if ORF moves it or fills in its title later.
- Followed shows are saved about 10 minutes after they end, in the year folders, while the program is running.
  If it was off, it catches up on up to 30 days; ORF deletes each show 30 days after it aired. A sleeping computer downloads nothing.
- A failed download is tried again after 10 minutes, then at growing intervals up to 6 hours.
- A download you cancel is not started again by itself. The same goes for a file you delete.
- `drs-follows.json` in the target folder holds the list.

## Shows without a download

ORF does not offer every show for download. Those are marked "Live only", and the tab of that name lists all of them that ORF has in its programme, about 8 weeks ahead. If you follow one, it is recorded from ORF's live stream:

- The computer must be on, awake and online while the show airs, and the program must be running.
  The program stops a Mac from falling asleep from an hour before until the end, but a closed lid still sends it to sleep.
- Recording runs from 1 minute before the planned start to 2 minutes after the end, so expect a little of the neighbouring shows.
- If the stream breaks off, it is opened again. If the program is restarted during the show, the recording goes on.
  What is missing is shown next to the show.
- "Also record live" under any coming show records it live and downloads it too, so you can compare the two.
  The recording is saved next to the download, with "(live)" in its name.
- "Record live for 1 minute" under "Following" writes `live-1-minute.mp3`.
- Whether a show is live only comes from ORF. If ORF withdraws a download only after the show has aired, it cannot be recorded any more.

## Exclude list

`drs-excludes.txt` in the target folder, one entry per line. It starts as a copy of `exclude.txt`. A show is hidden if its series or title contains the entry.
You can also exclude shows on the page.

## Limits

The ORF feed is undocumented and can change without notice. For private use only.
