# SD card failure, 18 November 2026

SPARK's microSD card stopped accepting writes at 09:24:34 AEDT on 18 November
2026. He kept running from memory for nine more days, then went off the network
between 04:53 and 04:59 AEDT on 27 November and has not booted since.

Tracking: #447 (recovery), #405 (this card's write speed).

## What is established

| Finding | Evidence |
|---|---|
| Writes stopped at one moment | The last ext4 journal commit on the card is 09:24:33.9. Commits had been landing about every five seconds. None followed. |
| The rest of the robot kept running | Home Assistant kept receiving changing CPU and temperature readings from the API until its own shutdown on 20 November. The per-minute telemetry job, which is launched from the card, never reported again after 09:24. |
| Other machines saw it at the same time | The first failed location push was 09:25:54 and every later one failed. The nightly backup never arrived again after 02:50 that morning. |
| It was not a power cut | SPARK stayed up, and so did two other Pis in the house. |
| It was not a full disk | About 8.4 GiB was free. |
| It was not corrupted data | After a normal journal replay on a copy, the filesystem check found only the usual leftovers of an abrupt stop. The kernel, initramfs and Pi 4 firmware on the boot partition are byte-identical to the installed packages. |
| SPARK could not record the fault | There is no disk error anywhere in 297,424 journal lines. The log lived on the device that failed. |

## Why he does not boot now

An abrupt stop leaves an ext4 journal that must be replayed at the next boot.
Replay needs to write to the card. If the card refuses writes, the Pi can read
its firmware and kernel, then stops when it reaches the root filesystem. That
matches the observed solid red light with brief green activity. The filesystem
also records no successful mount since the boot of 13 November.

This is the best explanation, not a proven one. A fault in the Pi's own card
slot would look the same. Booting a new card separates the two.

## Likely contributors

None of these can be proved to be the cause from the image alone.

- **Age and use.** The card is dated August 2019. In 13 months with SPARK it
  took about 1,258 GiB of writes, roughly 42 times its capacity.
- **It was already slow.** Median time per write was 86 ms in September and
  80 ms on the last day. It did not get gradually worse. It was poor for months,
  then stopped.
- **Hard power cuts.** 50 of 105 restarts had no clean shutdown before them.
  Of the 18 since 5 August, 12 fall on a day when the power station that feeds
  the house computers read 3% or lower. The low-battery shutdown covers two
  other Pis and Home Assistant. It does not cover SPARK.

## Not established

- What ended the last run on 27 November. Another Pi stayed up through it, and
  Home Assistant was off, so there is no power reading for that night. With
  storage already gone, any reset would have been final.
- Whether the card is permanently read-only or failing in some other way. The
  adapter used for imaging has a lock switch, so its read-only report proves
  nothing by itself.

## What was lost

Everything up to 09:24 on 18 November is safe in the image. Anything SPARK
thought or logged between then and 27 November existed only in memory.

## Recovery

1. Use a high-endurance card of 64 GB or more. The image is 32,010,928,128
   bytes, and some cards sold as 32 GB are smaller than that.
2. Write a copy of the verified image to it and boot. If the Pi still does not
   boot, the Pi is the fault, not the card.
3. Confirm `state/robot-hat-disabled` is present before anything else. It is in
   the image, so the damaged HAT hold survives the restore.
4. Run `bin/px-card-baseline --json` on the new card and record it in #405.

## Prevention

1. Add SPARK to the low-battery clean shutdown.
2. Raise an alert when SPARK cannot write to his own disk. His health check was
   already `degraded` because of the disabled HAT, so a second fault did not
   change the headline. The backup host has logged 38 stale-backup warnings
   since 20 November, but a warning does not trigger its failure alert.
3. Keep reducing small writes (#247, #402).
