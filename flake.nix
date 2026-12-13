{
  description = "beancount-importium";

  inputs = {
    nixpkgs.url = "github:nixos/nixpkgs/nixos-unstable";
    flake-utils.url = "github:numtide/flake-utils";
  };

  outputs = {
    self,
    nixpkgs,
    flake-utils,
  }:
    flake-utils.lib.eachDefaultSystem
    (
      system: let
        pkgs = import nixpkgs {
          inherit system;
        };
      in {
        devShell = pkgs.mkShell {
          LD_LIBRARY_PATH = "${pkgs.stdenv.cc.cc.lib}/lib:${pkgs.zlib}/lib";

          buildInputs = with pkgs; [
            python3
            uv

            ruff
            ty
            just
            git
            curl
          ];

          # nix python packages leak PYTHONPATH into the shell, which breaks
          # the uv-managed venv
          shellHook = ''
            unset PYTHONPATH
          '';
        };
      }
    );
}
