# Replace exactly one literal image: field in the named services: block.
# Unsupported YAML (inline maps, anchors on the image, multiple documents)
# produces a nonzero exit; callers only publish stdout on success.
{
    if ($0 ~ /^---|^\.\.\./) docs++
    if ($0 !~ /^[[:space:]]*(#|$)/) {
        match($0, /^ */); indent = RLENGTH
        line = substr($0, indent + 1)
        if (indent == 0) {
            services = (line ~ /^services:[[:space:]]*(#.*)?$/)
            if (services) sections++
            level = child = target = 0
        } else if (services) {
            if (!level) level = indent
            if (indent <= level) {
                key = line
                sub(/:[[:space:]]*(#.*)?$/, "", key)
                if (key ~ /^".*"$/ || key ~ /^\047.*\047$/) key = substr(key, 2, length(key) - 2)
                target = (indent == level && key == service)
                child = 0
            } else if (target) {
                if (!child) child = indent
                if (indent == child && line ~ /^image:[[:space:]]+/) {
                    if (line !~ /^image:[[:space:]]+["\047]?[a-zA-Z0-9_$][a-zA-Z0-9_.:@\/${}-]*["\047]?([[:space:]]+(#.*)?)?$/) invalid = 1
                    else {
                        sub(/image:[[:space:]]+[^[:space:]]+/, "image: " image)
                        replacements++
                    }
                }
            }
        }
    }
    print
}
END { if (invalid || sections != 1 || docs > 1 || replacements != 1) exit 1 }
