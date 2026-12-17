# Use an explicit proxy when one is already set. Otherwise adopt the proxy
# configured for this host (macOS system proxy). A machine without one is unchanged.
# Do not hard-code a proxy address. Another host's loopback is not this machine's proxy.
if [ -z "${https_proxy:-}${HTTPS_PROXY:-}" ] && command -v scutil >/dev/null 2>&1; then
  _yeti_https_enable=$(scutil --proxy | awk '/HTTPSEnable/{print $3; exit}')
  _yeti_https_host=$(scutil --proxy | awk '/HTTPSProxy /{print $3; exit}')
  _yeti_https_port=$(scutil --proxy | awk '/HTTPSPort/{print $3; exit}')
  if [ "${_yeti_https_enable}" = "1" ] && [ -n "${_yeti_https_host}" ] && [ -n "${_yeti_https_port}" ]; then
    export http_proxy="http://${_yeti_https_host}:${_yeti_https_port}"
    export https_proxy="http://${_yeti_https_host}:${_yeti_https_port}"
    export HTTP_PROXY="${http_proxy}"
    export HTTPS_PROXY="${https_proxy}"
  fi
  unset _yeti_https_enable _yeti_https_host _yeti_https_port
fi
