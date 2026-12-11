{
  description = "Nebula Commander service (ncclient) - the device-side service for Nebula Commander";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-25.11";
    flake-utils.url = "github:numtide/flake-utils";
  };

  outputs = { self, nixpkgs, flake-utils }:
    flake-utils.lib.eachDefaultSystem (system:
      let
        pkgs = nixpkgs.legacyPackages.${system};
      in
      {
        packages = rec {
          ncclient = pkgs.callPackage ./nix/client-package.nix {
            # Which commit this was built from, for the client's NixOS update check
            # (nix/client-package.nix sourceRev/sourceDate).
            sourceRev = self.rev or null;
            sourceDate = self.lastModified or null;
          };
          default = ncclient;
        };

        devShells.default = pkgs.mkShell {
          packages = with pkgs; [
            python313
            nebula
          ];
          shellHook = ''
            echo "ncclient dev shell. pip install -e . && python -m pytest tests"
          '';
        };

        # `nix flake check` builds this. A bare flake-schema check wouldn't catch an
        # option conflict that only surfaces when the module is evaluated as part of a
        # real NixOS system, which is what this does.
        checks.nixos-module-eval =
          (nixpkgs.lib.nixosSystem {
            inherit system;
            modules = [
              ./nix/client-module.nix
              ({ ... }: {
                boot.isContainer = true;
                system.stateVersion = "25.11";
                services.ncclient = {
                  enable = true;
                  server = "https://nebula.example.com";
                  enrollCodeFile = "/run/secrets/enroll-code";
                  acceptDns = true;
                };
              })
            ];
          }).config.system.build.toplevel;
      }
    )
    // {
      # Wrapped so the default package knows which commit it was built from, for the
      # client's update check (nix/client-package.nix sourceRev/sourceDate).
      nixosModules.default = { pkgs, lib, ... }: {
        imports = [ ./nix/client-module.nix ];
        services.ncclient.package = lib.mkDefault (pkgs.callPackage ./nix/client-package.nix {
          sourceRev = self.rev or null;
          sourceDate = self.lastModified or null;
        });
      };
      # Same module under its old name, for configs that imported `nixosModules.client`.
      nixosModules.client = self.nixosModules.default;
    };
}
