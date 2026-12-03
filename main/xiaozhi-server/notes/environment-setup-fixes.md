# 环境配置修复记录

## 问题一：Opus 库找不到

**错误信息：**
```
Exception: Could not find Opus library. Make sure it is installed.
```

**原因：**
`opuslib_next` 通过 `ctypes.util.find_library("opus")` 查找 Opus 库，但 Windows 上不会自动搜索 conda 环境的 `Library/bin/` 目录。

**解决方案：**
将 conda 环境的 DLL 目录添加到系统 PATH 环境变量。

**操作步骤：**
```powershell
# 永久添加到用户 PATH
[System.Environment]::SetEnvironmentVariable("PATH", "D:\app\KeyInstall\miniconda3\envs\xiaozhi-esp32-server\Library\bin;" + [System.Environment]::GetEnvironmentVariable("PATH", "User"), "User")
```

**验证：**
```powershell
# 检查 PATH 是否包含
[System.Environment]::GetEnvironmentVariable("PATH", "User") -split ";" | Select-String "xiaozhi"
```

**注意：** 修改后需重启 PyCharm 才能生效。

---

## 问题二：FFmpeg 8.0.1 DLL 依赖缺失

**错误信息：**
```
subprocess.CalledProcessError: Command '['ffmpeg', '-version']' returned non-zero exit status 3221225785.
```

**原因：**
conda-forge 的 ffmpeg 8.0.1 是动态编译版本，`avcodec-62.dll` 和 `avformat-62.dll` 依赖的某些 DLL 存在版本兼容问题（WinError 127: 函数找不到）。

**解决方案：**
降级到 ffmpeg 4.3.1，该版本依赖更简单且兼容性更好。

**操作步骤：**
```powershell
# 降级 ffmpeg
D:\app\KeyInstall\miniconda3\Scripts\conda.exe install -n xiaozhi-esp32-server -c conda-forge "ffmpeg<8" --force-reinstall -y
```

**验证：**
```powershell
$env:PATH = "D:\app\KeyInstall\miniconda3\envs\xiaozhi-esp32-server\Library\bin;" + $env:PATH
& "D:\app\KeyInstall\miniconda3\envs\xiaozhi-esp32-server\Library\bin\ffmpeg.exe" -version
```

---

## 环境信息

- **Conda 环境：** `xiaozhi-esp32-server`
- **Python 路径：** `D:\app\KeyInstall\miniconda3\envs\xiaozhi-esp32-server\python.exe`
- **DLL 目录：** `D:\app\KeyInstall\miniconda3\envs\xiaozhi-esp32-server\Library\bin`
- **FFmpeg 版本：** 4.3.1（降级后）
- **libopus 版本：** 1.6.1

---

## PyCharm 配置要点

1. **Conda 可执行文件路径：** `D:/app/KeyInstall/miniconda3/Scripts/conda.exe`（不是 `condabin/conda.bat`）
2. **系统环境变量：** 需要将 `Library\bin` 添加到 PATH（永久生效需重启 PyCharm）
3. **PyCharm 2024+ 配置位置：** `File → Settings → Project → Python Interpreter → Add Interpreter → Conda Environment`
