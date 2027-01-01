{
  lib,
  buildGoModule,
}:
buildGoModule {
  pname = "spaces-gateway";
  version = "0.1.0";

  src = ./.;
  vendorHash = null;

  subPackages = [
    "cmd/spaces-gateway"
    "cmd/spaces"
  ];

  checkPhase = ''
    runHook preCheck
    go test -v ./...
    runHook postCheck
  '';

  meta = with lib; {
    description = "Self-hosted Hugging Face Spaces gateway, portal UI, and CLI for homelab";
    license = licenses.mit;
    mainProgram = "spaces";
    platforms = platforms.linux;
  };
}
