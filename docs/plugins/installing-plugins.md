(installing-plugins)=
# Installing plugins

Plugins must be installed in the same virtual environment as LLM itself.

You can find names of plugins to install in the {ref}`plugin directory <plugin-directory>`

Use the `llm install` command (a thin wrapper around `pip install`) to install plugins in the correct environment:
```bash
llm install llm-gpt4all
```
Plugins can be uninstalled with `llm uninstall`:
```bash
llm uninstall llm-gpt4all -y
```
The `-y` flag skips asking for confirmation.

Note that plugins installed with `llm install` live in the same virtual environment as LLM itself. If you upgrade LLM using `uv tool upgrade llm`, `pipx upgrade llm` or `brew upgrade llm` that environment is replaced and the plugins are lost - see {ref}`upgrading to the latest version <upgrading-to-the-latest-version>` for how to upgrade while keeping your plugins. Run `llm plugins` to check which plugins are currently installed.

You can see additional models that have been added by plugins by running:
```bash
llm models
```
Or add `--options` to include details of the options available for each model:
```bash
llm models --options
```
To run a prompt against a newly installed model, pass its name as the `-m/--model` option:
```bash
llm -m orca-mini-3b-gguf2-q4_0 'What is the capital of France?'
```

(installing-plugins-offline)=
## Installing plugins without internet access

You can install LLM and its plugins from a directory containing Python wheels (a wheelhouse) without using a package index.

On a machine with internet access and the same operating system, CPU architecture and Python version as the offline machine, download LLM, the plugin and their dependencies:

```bash
python -m pip download --only-binary=:all: --dest wheelhouse llm llm-gpt4all
```

If LLM is already installed on the offline machine, specify its version (shown by `llm --version`) instead of downloading the latest version. If a dependency does not provide a compatible wheel, you may need to build wheels on the connected machine using `pip wheel`.

Copy the `wheelhouse` directory to the offline machine. Run the following commands from its parent directory. If you don't already have LLM installed, create and activate a Python virtual environment and install LLM into it:

```bash
python -m pip install --no-index --find-links ./wheelhouse llm
```

To install the plugin into LLM's environment on Linux or macOS, run:

```bash
PIP_NO_INDEX=1 PIP_FIND_LINKS=./wheelhouse llm install llm-gpt4all
```

On Windows, run the following in PowerShell. Use a separate PowerShell session that you can close after installation, so the pip settings don't affect subsequent commands.

```powershell
$env:PIP_NO_INDEX = "1"
$env:PIP_FIND_LINKS = ".\wheelhouse"
llm install llm-gpt4all
```

The environment variables are passed through to pip by `llm install`. The relative wheelhouse path avoids problems with spaces in the parent directory: pip splits the value of `PIP_FIND_LINKS` on whitespace. Run `llm plugins` to verify that the plugin is installed.

### Preparing local models

Installing a plugin does not install its model weights. Depending on the plugin, you may also need a model catalog, model files and other runtime dependencies.

For example, with [llm-gpt4all](https://github.com/simonw/llm-gpt4all) (version 0.4):

- On the connected machine, with the plugin installed, use `llm models list` to cache the model catalog. Obtain the model you want to run using the plugin's instructions.
- Copy the catalog file `gpt4all_models3.json` to the LLM user data directory on the offline machine. The parent directory of the file reported by `llm logs path` is the LLM user data directory, including when you set a custom `LLM_USER_PATH`. You do not need to copy logs or API keys.
- Copy the selected model file to the GPT4All model directory on the offline machine: `~/.cache/gpt4all` on Linux and macOS, or `%USERPROFILE%\.cache\gpt4all` on Windows.

Run `llm models list` to check the cached model catalog. The plugin tries to refresh an older catalog and falls back to the cached copy if the download fails. This lists models but does not verify that their weight files and runtime dependencies are available locally.

Other plugins use different locations and may have additional requirements. Plugins for hosted models (such as OpenAI or Anthropic API models) still need access to the remote service. Installing those plugins or caching responses does not make the models themselves available offline.

## Listing installed plugins

Run `llm plugins` to list installed plugins:

```bash
llm plugins
```
```json
[
  {
    "name": "llm-anthropic",
    "hooks": [
      "register_models"
    ],
    "version": "0.11"
  },
  {
    "name": "llm-gguf",
    "hooks": [
      "register_commands",
      "register_models"
    ],
    "version": "0.1a0"
  },
  {
    "name": "llm-clip",
    "hooks": [
      "register_commands",
      "register_embedding_models"
    ],
    "version": "0.1"
  },
  {
    "name": "llm-cmd",
    "hooks": [
      "register_commands"
    ],
    "version": "0.2a0"
  },
  {
    "name": "llm-gemini",
    "hooks": [
      "register_embedding_models",
      "register_models"
    ],
    "version": "0.3"
  }
]
```

(llm-load-plugins)=
## Running with a subset of plugins

By default, LLM will load all plugins that are installed in the same virtual environment as LLM itself.

You can control the set of plugins that is loaded using the `LLM_LOAD_PLUGINS` environment variable.

Set that to the empty string to disable all plugins:

```bash
LLM_LOAD_PLUGINS='' llm ...
```
Or to a comma-separated list of plugin names to load only those plugins:

```bash
LLM_LOAD_PLUGINS='llm-gpt4all,llm-cluster' llm ...
```
You can use the `llm plugins` command to check that it is working correctly:
```
LLM_LOAD_PLUGINS='' llm plugins
```
