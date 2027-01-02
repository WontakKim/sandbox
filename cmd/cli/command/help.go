package command

const Help = `Usage: sbx COMMAND [OPTIONS]

Run a command in the current directory or select a project with -w.
  sbx run [OPTIONS] [-- ARGS...]      Run the image command.
  sbx shell [OPTIONS] [-- ARGS...]    Run Bash instead.
  sbx exec [OPTIONS] -- COMMAND [ARGS...]
                                      Run a command directly.

  --image IMAGE             Select ubuntu, claude, codex, pi or a global image.
  -w, --workspace DIRECTORY Share this project read-write; its top-level .sbx
                            directory is read-only in the workspace.
  -i, --isolated            Use a fresh home and writable filesystem. Project
                            files, approved shares and localhost stay shared.
  -f, --forward PORT        Serve a guest TCP port on Mac 127.0.0.1. Any local
                            client can connect.
  -r, --reverse PORT        Let guest processes reach a Mac loopback TCP port
                            via host.sbx. Repeat -f or -r for more ports
                            (1024-65535). Each replaces its own configured list.
  --no-config               Skip global and project settings, including
                            outbound restrictions, and automatic Host imports.
                            Launches also skip the project recipe and allow
                            outbound connections by default, subject to
                            built-in exclusions. This is not a restricted run
                            and does not bypass trust checks.

Without --image, sbx selects .sbx/Containerfile only for trusted projects with
settings enabled. It builds the selected recipe when needed. A failed build
stops the launch. With settings enabled and no recipe, sbx uses the project
default image, then the global default, then Ubuntu. With settings disabled,
sbx uses Ubuntu unless you specify --image.

Review .sbx/config.yaml, .sbx/Containerfile and its COPY inputs before trusting
a project. Project settings can override ~/.sbx/config.yaml. Trust persists
across future changes to settings and build inputs. Later launches can
automatically rebuild the image. Builds can use the network even if workspace
rules block outbound connections. Review requests to share Mac files,
credentials or your SSH agent.

Compatible commands using the same image share temporary changes until the
last of them exits. The workspace stops after its last command. Edits to Mac
files remain. Don't put secrets in arguments: other processes can see them.

Inspect and manage workspaces:
  sbx ls [ID] [--running]             List workspaces and recovery status.
  sbx ps [ID] [--image IMAGE]         List processes.
  sbx stop [ID | -w DIR | -a] [-f]    Stop the current or selected workspace.
                                      -a, --all selects all workspaces.
                                      -f, --force asks before ending processes
                                      and descendants. Unsaved work may be lost.
  sbx trust revoke                    Revoke trust for the current project.

Use an ID from sbx ls or a unique prefix of at least 12 hexadecimal digits.
Use -q, --quiet for IDs only with ls or ps. Use --format table or --format json
with ls, ps or images.

Images and prepared caches:
  sbx images                          List image status and logical sizes.
  sbx build [IMAGE] [-w DIR] [--no-config]
                                      Rebuild the project's .sbx/Containerfile
                                      or a named builtin or global image.
  sbx cache ls                        List allocated and exclusive space.
                                      Allocated includes shared blocks; ? means unknown.
  sbx cache remove IMAGE              Remove one prepared cache. Use . for this project.
                                      The packed image remains.
  sbx cache prune [--all]             Remove obsolete caches and unfinished data.
                                      --all includes valid caches. Images remain.

Examples:
  sbx run --image claude -- --version
  sbx exec -- git status
  sbx stop ID --force                 Confirm only after saving unsaved work.

-h, --help    Show this help.     -v, --version    Print the sbx version.
`
