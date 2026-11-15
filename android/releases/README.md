# AnswerBit Helper 发布包

## 0.2.8（versionCode 10）

- APK：`AnswerBitHelper-0.2.8.apk`
- 大小：2,840,473 bytes
- SHA-256：`9d70eaef3ccfa8828800abd665f97e8128f32bdb406adde7ad9e28a62ea68cb5`
- minSdk：26 / targetSdk：35
- 签名证书 SHA-256：`5d74039ec6f2da9ed8af425766952d3a3f51a9dddf720870991b07a47900479a`
- 签名证书 SHA-1：`36:6F:58:C1:57:28:22:55:05:06:29:ED:60:C6:3B:C9:C6:EE:80:57`
- 签名证书 MD5：`23bf47a0f9069f5ef3f3709f22704514`
- keystore：`F:\安卓签名\keys\answerbit-helper.jks`（口令在 `answerbit-helper-credentials.txt`；**不要提交仓库，务必备份**）
- 构建：设置 `ANSWERBIT_HELPER_*` 环境变量后 `gradlew assembleRelease`

## 签名复核

`apksigner` 路径（Android SDK build-tools 35.0.0）：

```text
%LOCALAPPDATA%\Android\Sdk\build-tools\35.0.0\apksigner.bat
```

复核命令（在仓库根目录执行）：

```powershell
& "$env:LOCALAPPDATA\Android\Sdk\build-tools\35.0.0\apksigner.bat" verify --verbose --print-certs android\releases\AnswerBitHelper-0.2.8.apk
```

2026-11-15 实测输出（结论：验签通过，证书 SHA-256 与上表一致）：

```text
Verifies
Verified using v1 scheme (JAR signing): false
Verified using v2 scheme (APK Signature Scheme v2): true
Verified using v3 scheme (APK Signature Scheme v3): false
Verified using v3.1 scheme (APK Signature Scheme v3.1): false
Verified using v4 scheme (APK Signature Scheme v4): false
Verified for SourceStamp: false
Number of signers: 1
Signer #1 certificate DN: CN=AnswerBit Helper, OU=Collector, O=AnswerBit, L=Beijing, ST=Beijing, C=CN
Signer #1 certificate SHA-256 digest: 5d74039ec6f2da9ed8af425766952d3a3f51a9dddf720870991b07a47900479a
Signer #1 certificate SHA-1 digest: 366f58c157282255050629ed60c63bc9c6ee8057
Signer #1 certificate MD5 digest: 23bf47a0f9069f5ef3f3709f22704514
Signer #1 key algorithm: RSA
Signer #1 key size (bits): 2048
Signer #1 public key SHA-256 digest: a5575724746501323f556c664b5753a013c80b124c7507e107f818e36b2113af
Signer #1 public key SHA-1 digest: 856dc7448bdf3fe91783b7179312a8a844d41cee
Signer #1 public key MD5 digest: def1a1cd3c98367dd876b9cf7345c42f
```

安装前可用 `apksigner verify --print-certs` 对比证书 SHA-256。
