<p align="center"><img src="../assets/ok-sp.png" width="160" height="160" alt="ok-sp"></p>
<h1 align="center">ok-sp</h1>
<p align="center">QQ group <strong>698130590</strong></p>
<p align="center">A visual daily assistant for Silver Palace on Windows, built with <a href="https://github.com/ok-oldking/ok-script">ok-script</a>.</p>
<p align="center"><strong>English</strong> · <a href="../README.md">简体中文</a></p>

This unofficial project is for study only. Use it at your own risk. Check the game rules and the scope of your authorization before use. Automated input may result in account penalties.

For the PyAppify version manager, choose the standard `-setup-0.0.29.exe` installer. The separate `-http-update.exe` installer and the portable ZIP use GitHub release packages through the app's About page. Use a separate directory when changing formats. Public downloads include 398 approved recognition templates.

## Running a daily session

1. Use the Simplified Chinese PC client at 1920 × 1080. Any 16:9 client from 1280 × 720 to 3840 × 2160 is accepted, for example 1366 × 768; sizes other than 1920 × 1080 are checked offline only. At any other size or ratio, for example 1920 × 1200, starting from the app shows a notice above the game that says what to change. While **分辨率不对时自动改** is on in the 高级 settings, the app resizes the window itself, to the largest of 3840 × 2160, 2560 × 1440 and 1920 × 1080 that fits the screen, or to a smaller 16:9 size on small screens. A command-line start (`-t`) does not resize; it stops and says what to do. A supported size is changed only if you pass `--resize`. Leave one game window open in the world or on the Esc menu.
2. Download the Windows x64 `-full-` ZIP from [GitHub Releases](https://github.com/Xicheng-Z/ok-sp/releases/latest), extract it and run the top-level `ok-sp.exe`. A module that needs a missing template cannot claim rewards.
3. Select **一键日常** (Daily tasks). Choose tasks under **全部** (All), review their order under **已选** (Selected), then click **运行** (Run) in the upper right. Keep the game in the foreground.
4. Check the result and the local report in `reports/daily/`. If a claim is unresolved, verify it manually before running again. Keep pending records intact.

![Daily tasks in the 晴空渐变 theme, with the task list on the left and selectable cards on the right](daily-ui.png)

*This screenshot shows the development build. Click the arrow on a task card to edit its settings. To use the same background, open 外观 (Appearance) in the upper right of the window and choose 晴空渐变 (Sky Gradient).*

Run `ok-sp.exe --tools` for diagnostics. PyAppify uses GitHub Releases for updates. See the [test record](../TEST-RESULT.txt) and [third-party notices](../THIRD_PARTY.md) for the verification scope and license details.

## Installing and updating with OK-Manager

[OK-Manager](https://github.com/ok-oldking/ok-manager/releases/latest) is a separate upstream app. It lists this project from **v0.1.57**. Labels below are from OK-Manager v0.1.59's English UI strings and have not been walked through on a real PC. The full Chinese guide is in [ok-manager.md](ok-manager.md).

1. **Check the version** under **About** → **Version**. From v0.1.51 to v0.1.56, the catalog entry **OK-SP (Silver Palace)** (Chinese UI: 「OK-SP（白银之城助手）」) is Els00Qan's project, not this one. Older versions do not list Silver Palace. To update OK-Manager itself, click **Check for Updates** in **About**, then **Update & Restart**; installed projects and settings are kept. You can also download the `-setup.exe` file from its latest release.
2. **Add the project.** On **Projects**, click **Add Project** → **Built-in project…** and choose **Silver Palace ok-sp (Xicheng-Z)**. Two projects are named ok-sp, so check the author in brackets. This one is Xicheng-Z; **Silver Palace ok-sp (Els00Qan)** is a different project, and so is **Silver Palace ok-spa (yiboTvT)**.
3. **Before choosing a source, check whether ok-sp is already on your PC.** If it is, including a copy you added earlier as a **Custom script…**, prefer **Use Existing Local Install** with the original folder, so its settings and pending-claim records stay where they are. Unresolved pending records in the old folder are not moved to a new install. Before installing from GitHub or MirrorChyan into a new folder, resolve every pending record in the old folder and confirm in game that the rewards arrived; otherwise running the new folder may claim rewards twice.
4. **Choose a source.** These are the three common choices; OK-Manager may also list net-disk or local Git options. **Download from GitHub** is free and installs stable releases only. **Download from MirrorChyan** needs a CDK and uses the `stable` channel. If ok-sp is already on your PC, choose **Use Existing Local Install** and select the folder with `ok-sp.exe`. Nothing is downloaded, online updates still work, and your settings and pending-claim records stay in that folder. They are all in the `configs` folder (`data\apps\ok-sp\working\configs\` relative to the folder with `ok-sp.exe` in a portable package, the repository root when run from source): `daily-pending.json`, `daily-pending-coffee.json`, `daily-pending-vine-shop.json` and `estate-pending.txt`.
5. **Open the app once.** Click **Open UI** to finish first-run setup and check that it connects to the game window.
6. **Turn on updates.** Expand the project card (tooltip "Show or hide project options") and tick **Update before run**. OK-Manager then checks for and installs updates before manual and queued runs. Turn on **In queue** to add it to the queue. To update by hand, click **Check All Updates** on **Projects**; when updates are found the button changes to **Update All (N)**, and a second click installs them. You can also click **Update** on the card when a new version is available.

| What to update | Where |
| --- | --- |
| OK-Manager itself | **About** → **Check for Updates** → **Update & Restart**; installed projects and settings are kept |
| ok-sp in OK-Manager | **Update before run** or **Update** on the card; **Check All Updates** → **Update All (N)** on **Projects** |
| ok-sp run without OK-Manager | ok-sp's own About page |

Updating OK-Manager does not update ok-sp, and updating ok-sp does not update OK-Manager.

If there is no **Update before run** option, check in this order: the OK-Manager version; whether ok-sp was added as a **Custom script…** (custom scripts are not updated; add it again as a built-in project, preferring **Use Existing Local Install** with the original folder as in step 3); whether the card is the Xicheng-Z project; and whether an existing local install should be added with **Use Existing Local Install**.

- You never need to delete an old folder or extract a new package over it.
- Choosing GitHub or MirrorChyan installs into OK-Manager's own folder, so settings and pending records in an old folder do not move with it. If the old folder has pending records, resolve them there first and confirm in game that the rewards arrived. Do not run the new folder while any record is unresolved, or rewards may be claimed twice.
- To take an old card off the list:
  - Built-in card: **Uninstall** → **Keep files**. This removes only OK-Manager's settings and queue settings for it and keeps every file in the install folder.
  - Custom-script card: the button is **Remove**. It takes the script off the list and keeps the file.
  - **Never choose Delete files**, especially for a card added with **Use Existing Local Install**. It permanently deletes the original folder, including its settings and pending records.

OK-Manager does not show beta builds. Current beta tags are named `vX.Y.Z-beta.N` and are marked Pre-release and titled 「测试版」 on GitHub (the older v0.0.19 to v0.0.24 prereleases have no `-beta` suffix). OK-Manager's GitHub source sets `includePrereleases: false` and its MirrorChyan source uses the `stable` channel, so the newest version it shows is the [latest stable release](https://github.com/Xicheng-Z/ok-sp/releases/latest). To try a beta:

1. Resolve every pending record in your stable folder first and confirm in game that the rewards arrived. Do not run the beta while any record is unresolved: the new folder has none of them and may claim rewards twice.
2. Download `ok-sp-win32-Windows-full-vX.Y.Z-beta.N.zip` from a Pre-release on [Releases](https://github.com/Xicheng-Z/ok-sp/releases). A manual install needs only this ZIP; the other assets on the page (the update index, checksums and sometimes task recordings) do not need to be installed. To verify the download, use `SHA256SUMS.txt` on the same page.
3. Extract it with its internal paths into a new empty folder, not into OK-Manager's install folder or an existing ok-sp folder. The ZIP has its own `ok-sp` folder, so you get:

   ```text
   <new folder>\ok-sp\ok-sp.exe   start here
   <new folder>\ok-sp\data\       program files, Python and settings; do not start anything in here
   ```

4. Close the running ok-sp, then start `<new folder>\ok-sp\ok-sp.exe`.

The beta folder keeps its settings and pending records apart from the stable folder, and neither knows about the other's records. Before switching back, resolve the beta folder's pending records in the same way. Run the beta manually; do not add it to OK-Manager or let OK-Manager update it.

## Contributors

Thanks to everyone who contributed code, improved the docs, tested the app or reported issues. [Meet the contributors](../README.md#贡献者) · [View contributions on GitHub](https://github.com/Xicheng-Z/ok-sp/graphs/contributors)
