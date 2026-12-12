#!/bin/sh
# ============================================================
# DS Pocket 壳构建脚本（无 gradle，纯命令行工具链）
# 用法：在 android/ 目录执行  ./build.sh
# 前置：jdk（javac/java 8+）、python3、unzip、curl
# 产物：../DSPocket.apk（用 ../dsapp.keystore 签名，密码 dsapp2026）
# 注意：build-tools 自带的 d8 有 NPE bug，统一用 R8 jar 编 dex
# ============================================================
set -e
cd "$(dirname "$0")"
mkdir -p build build/classes assets
cp -f ../app.html assets/app.html

# ---------- 1. 工具链自取（缺什么补什么，一次性约 100MB） ----------
if [ ! -f build/android.jar ]; then
  echo "== 下载 platform android.jar =="
  curl -sL -o build/platform.zip https://dl.google.com/android/repository/platform-34-ext7_r03.zip
  rm -rf build/plat; mkdir -p build/plat
  unzip -o -q build/platform.zip -d build/plat
  f=$(find build/plat -name android.jar | head -1)
  mv "$f" build/android.jar
fi
if [ ! -x build/tools/aapt ]; then
  echo "== 下载 build-tools 34 =="
  curl -sL -o build/bt.zip https://dl.google.com/android/repository/build-tools_r34-linux.zip
  rm -rf build/bt build/tools; mkdir -p build/bt
  unzip -o -q build/bt.zip -d build/bt
  d=$(find build/bt -maxdepth 1 -type d -name 'android-*' | head -1)
  mv "$d" build/tools
fi
if [ ! -f build/r8.jar ]; then
  echo "== 下载 R8 9.6.1 =="
  curl -sL -o build/r8.jar https://dl.google.com/dl/android/maven2/com/android/tools/r8/9.6.1/r8-9.6.1.jar
fi

# ---------- 2. javac（具名内部类，兼容 d8 的匿名类 bug） ----------
echo "== javac =="
javac -source 8 -target 8 -nowarn -bootclasspath build/android.jar \
      -d build/classes src/com/leeck/dsapp/MainActivity.java

# ---------- 3. R8 编 dex（--lib 传 android.jar，避免 desugaring 警告） ----------
echo "== R8 dex =="
rm -f build/classes.dex
java -cp build/r8.jar com.android.tools.r8.D8 --release --min-api 21 \
     --lib build/android.jar --output build $(find build/classes -name '*.class')

# ---------- 4. aapt 打资源包 ----------
echo "== aapt =="
build/tools/aapt package -f -M AndroidManifest.xml -S res -A assets \
     -I build/android.jar -F build/base.apk

# ---------- 5. 注入 classes.dex ----------
python3 - <<'EOF'
import zipfile
zin = zipfile.ZipFile('build/base.apk')
zout = zipfile.ZipFile('../DSPocket.apk.new', 'w', zipfile.ZIP_DEFLATED)
for it in zin.infolist():
    if it.filename == 'classes.dex': continue
    zout.writestr(it, zin.read(it.filename))
zout.write('build/classes.dex', 'classes.dex')
zout.close()
print('apk 组装完成')
EOF

# ---------- 6. zipalign + 签名 ----------
echo "== zipalign + apksigner =="
build/tools/zipalign -f 4 ../DSPocket.apk.new build/aligned.apk
build/tools/apksigner sign --ks ../dsapp.keystore --ks-pass pass:dsapp2026 \
     --ks-key-alias dsapp --out ../DSPocket.apk build/aligned.apk
rm -f ../DSPocket.apk.new build/aligned.apk
build/tools/apksigner verify --print-certs ../DSPocket.apk | head -6
echo "== 完成: $(ls -l ../DSPocket.apk | awk '{print $5}') 字节 =="
