# Code signing policy · 코드 서명 및 릴리즈 정책

## 현재 상태

- Windows용 XDF 0.3.51은 미서명입니다. macOS 0.3.45 앱과 DMG는 Developer ID 서명·Apple 공증 및 Gatekeeper 검증을 완료했습니다.
- macOS 소스 검사 587개와 세부 검사 167개, 앱 내부 기능, PDF 작업 프로세스와 HWPX 서식 검사 통과. Finder 방식 복사 후 서명을 확인. PDF 기본 연결·실제 입력 장치·인쇄 조작·macOS 15 실기기·다른 Mac 설치는 추가 확인 필요. [0.3.45 검증 기록](docs/검증-0.3.45.md).
- Windows 0.3.51의 소스·OCR·탐색기 확장 구성 요소 및 Windows Server 2022 설치·파일 대조·앱 실행·문서 처리·제거 결과를 기록했습니다. [Windows 빌드](https://github.com/Keilkim/ADF/actions/runs/48336930790) · [0.3.51 검증 기록](docs/검증-0.3.51.md)
- Windows 11 Home에서도 GitHub에 업로드한 최종 설치 파일로 격리 설치, 파일 1,156개 대조, 설치된 앱 실행·문서 처리와 제거를 확인했습니다. 검사 전후의 기존 설치와 PDF 연결도 일치했습니다.
- Windows Server 2022에서 공개된 0.3.47, 0.3.48, 0.3.49, 0.3.50을 각각 설치하고 전용 패치로 0.3.51로 업데이트했습니다. 네 버전 모두 파일 대조, 열었던 PDF로 재시작, 제거를 통과했습니다. 0.3.46 이하는 전체 설치 파일로 업데이트합니다.
- Windows 11과 Windows Server 2022에서 탐색기 확장 구성 요소 검사 16,276개가 통과했습니다. 두 환경 모두 실제 우클릭 메뉴에 XDF 명령이 정확히 한 번 나타나는 검사는 실패했습니다. 실제 입력 장치와 인쇄 조작은 추가 확인이 필요합니다.
- 2026년 9월 12일 유지관리자 승인으로 미서명 Windows 0.3.26을 홈페이지에 공개하며, 실행 차단·경고 가능성을 다운로드 버튼 옆에 안내.
- GitHub·Vercel 게시 자체가 Windows의 서명·평판 판정을 바꾸지는 않음.
- 보안 정책을 해제하거나 포장 형식을 바꿔 차단을 우회하는 배포 절차는 제공하지 않음.

기존 빌드의 해시와 검증 기록은 해당 GitHub 릴리즈에서 확인합니다. 새로운 서명 또는 재빌드는 새로운 릴리즈로 게시하며 기존 설치 파일을 같은 이름으로 교체하지 않습니다.

## SignPath Foundation 신청 현황

2026년 9월 10일 SignPath Foundation에 무료 오픈소스 서명 지원을 신청했으나, 9월에 공개 인지도(GitHub 스타·포크·기여자, 외부 글과 언급 등)가 아직 부족하다는 이유로 승인되지 않았습니다. 인지도가 쌓이면 다시 신청할 수 있습니다. 그 전까지는 유료 코드 서명 인증서를 검토하며, 실제 서명은 아직 완료되지 않았습니다. 스마트 앱 컨트롤은 신뢰된 인증 기관의 서명이 없는 새 파일을 막으므로, 서명 전까지 설치한 ADF의 자동 업데이트는 스마트 앱 컨트롤이 켜진 PC에서 자동 설치 대신 다운로드 페이지를 안내합니다.

## 담당자와 승인

현재 저장소 유지관리자는 [Keilkim](https://github.com/Keilkim)입니다.

- Committers and reviewers: [Keilkim](https://github.com/Keilkim).
- Signing approver: [Keilkim](https://github.com/Keilkim).
- 모든 서명 요청은 유지관리자가 소스·빌드 결과와 배포 내용을 검토한 뒤 수동으로 승인합니다.
- SignPath 연동 전에 GitHub와 SignPath 계정의 다중 인증 설정을 확인합니다.

기본 PDF 작업과 도장 보관은 로컬에서 처리합니다. Gemini HWPX 변환과 전송 항목을 선택한 경우 해당 페이지의 이미지·텍스트를 Google에 보냅니다. [데이터 보관 안내](https://adf-desktop.vercel.app/privacy)에는 로컬 보관과 웹사이트·다운로드 호스팅의 처리 범위가 있습니다.

## 지원 심사와 연동 전 확인할 조건

공개 저장소, 프로젝트 설명, 라이선스 고지, 설치 파일과 대응 소스 제공 경로를 준비했습니다. 지원 심사와 연동 단계에서 유지관리자가 확인할 항목은 다음과 같습니다.

1. [지원 조건](https://signpath.org/terms.html)의 유지관리·공개 릴리즈·프로젝트 신뢰도 요건과 전체 구성 요소의 라이선스 조건. Qt·PyMuPDF 등 이중 라이선스 구성 요소에 대한 적격성은 제공자에게 확인.
2. GitHub 및 서명 서비스의 다중 인증, 작성·검토·릴리즈 승인 담당자.
3. 공개 소스와 결과물을 연결할 검증 가능한 빌드 및 서명할 바이너리의 범위. XDF 실행 파일, 탐색기 확장 DLL, 설치 파일과 내부 로더의 서명 범위를 확인.
4. 외부 라이브러리의 서명 범위. Foundation 인증서로 타 프로젝트의 바이너리를 임의로 서명할 수 없음.
5. 서비스 승인 후 공식 연동 설정과 릴리즈별 서명 승인. 승인 전부터 자동 서명되는 것으로 표시하지 않음.

서비스 가입, 신원 확인, 다중 인증 및 조직 역할 설정은 유지관리자의 실제 계정에서 완료해야 합니다. 인증서·토큰은 저장소에 넣지 않고 GitHub Actions 비밀 또는 제공자의 지원 경로로 관리합니다.

지원이 승인되고 실제 연동이 완료되면 SignPath가 요구하는 제공자·인증서 고지를 추가합니다. 승인 전에는 SignPath가 XDF를 서명하거나 보증하는 것으로 표시하지 않습니다.

## 검증 가능한 Windows 빌드

[Windows build 워크플로](.github/workflows/windows-build.yml)는 유지관리자가 수동 실행하며 GitHub에서 제공하는 Windows 실행기에서 공개 소스로 빌드합니다. 소스·OCR 검사, 네이티브 DLL 구성 요소 검사와 설치 패키지 정적 검사를 거쳐 커밋과 실행 번호가 붙은 미서명 검토용 아티팩트를 7일간 보관합니다. 보관 대상은 XDF 실행 파일·확장 DLL과 대응 소스, 검사 기록입니다. `retain_installer`를 선택한 수동 실행은 설치 시험에 사용할 미서명 설치 파일도 별도 아티팩트로 7일간 보관합니다. 이 선택은 공개 릴리즈 게시나 서명 승인이 아닙니다. 빌드 결과와 실행 기록은 [GitHub Actions](https://github.com/Keilkim/ADF/actions/workflows/windows-build.yml)에서 확인합니다.

GitHub Windows Server 실행기의 실제 탐색기 메뉴 조합 검사는 [초기 실행](https://github.com/Keilkim/ADF/actions/runs/34458193465)에서 실패했습니다. 워크플로는 이 검사를 계속 별도로 실행하고 실패도 빌드 요약·기록에 표시하지만 미서명 검토용 빌드를 중단시키지는 않습니다. CI 성공을 최종 릴리즈 검증 완료로 해석하지 않으며, 지원 대상 Windows 10/11에서 탐색기 메뉴와 설치한 앱을 별도로 검증해야 합니다. 기본 로컬 빌드에서는 전체 네이티브 검사 실패가 여전히 빌드를 중단시킵니다.

기본 빌드는 GitHub 릴리즈를 자동 게시하거나 서명을 요청하지 않습니다. `release_run_id`와 `release_tag`를 지정하는 별도 수동 실행은 성공한 빌드의 설치 파일에서 대응 소스를 꺼내 해시를 검사하고, 해당 빌드 커밋을 가리키는 기존 초안 릴리즈에만 업로드합니다. 공개 게시는 유지관리자 승인 후 별도로 수행합니다. Windows Server 2022 실행기에서는 격리된 설치·전체 설치 파일 해시 대조·설치 앱 기능·병합/분할 작업·독립 도구 창·제거를 검사합니다. Windows 10/11의 실제 사용자 환경과 탐색기 메뉴는 별도로 확인해야 합니다. 0.3.50 Windows 릴리즈는 이 워크플로에서 만든 미서명 파일입니다.

## macOS 서명과 공증

Mac용 앱과 DMG는 Apple Developer ID Application 인증서 **SEONGHUN KIM (팀 ID TZQ9JL6R7R)**으로 서명하고 Apple 공증을 받은 뒤 배포합니다. SignPath 지원을 신청한 Windows 서명과는 별개입니다.

- [Mac 빌드 스크립트](scripts/build-macos.sh)는 PyInstaller로 앱의 모든 실행 파일·라이브러리를 hardened runtime과 보안 타임스탬프로 서명하고, DMG도 같은 인증서로 서명합니다.
- [권한 파일](installer/xdf.entitlements)은 LGPL 라이브러리를 사용자가 교체할 수 있도록 라이브러리 서명자 일치 검사만 끕니다.
- 공증은 `xcrun notarytool`로 앱과 DMG를 각각 제출하고, 승인 결과를 붙여(staple) 인터넷 없이 처음 실행해도 Gatekeeper가 확인할 수 있게 합니다.
- 인증서 개인 키와 공증용 앱 암호는 빌드하는 Mac의 키체인에만 두며 저장소에 넣지 않습니다.
- 서명·공증한 파일도 유지관리자가 소스·빌드 결과와 검증 기록을 확인한 뒤 수동으로 게시합니다.

Mac 배포 파일마다 서명·공증 결과와 Gatekeeper 판정을 해당 릴리즈의 배포 상태 기록(`release/배포상태-<버전>-macOS.md`)과 GitHub 릴리즈에 남기며, 공증을 받지 못한 파일은 배포하지 않습니다.

## 서명 후 배포 확인

서명된 앱·탐색기 확장·설치 파일을 확인하고, 새 설치 파일을 서명한 뒤 최종 SHA-256을 생성합니다. 보안 정책을 유지한 Windows에서 설치·실행·문서 저장·도장 보관·OCR 및 업데이트를 검증합니다. 서명한 설치 파일이 스마트 앱 컨트롤을 통과하면 `xdf/updates.py`의 `smart_app_control_blocks_updates`가 `False`를 돌려주도록 바꿔, 스마트 앱 컨트롤이 켜진 PC도 자동 업데이트를 받게 합니다. 검증되지 않은 항목은 릴리즈 노트에 남깁니다. 유효한 서명이 있어도 모든 SmartScreen 경고가 즉시 사라진다고 보장하지 않습니다.

참고: [Microsoft의 서명·평판 설명](https://learn.microsoft.com/en-us/windows/apps/package-and-deploy/smartscreen-reputation), [SignPath Foundation](https://signpath.org/terms.html).
