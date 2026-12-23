#!/usr/bin/env bash
#
# given a character reference sheet containing multiple
# non-overlapping images of a character, split each one out
# into a separate image.
#
# written in two passes by Google search AI, then cleaned up
# for actual CLI functionality.

# number of pixels required to consider something a component.
# lower threshold if you're missing components, raise it if magick
# starts grabbing random partials
#
threshold=10000

image="$1"
if [ ! -f "$image" ]; then
    echo "usage: $0 image"
    exit 1
fi

bboxes=$(magick $image -fuzz 10% -fill black -opaque white \
    -draw "color 0,0 floodfill" \
    -draw "color %[fx:w-1],%[fx:h-1] floodfill" \
    -fill white +opaque black -type bilevel \
    -define connected-components:verbose=true \
    -define connected-components:area-threshold=$threshold \
    -connected-components 8 null: | grep "gray(255)" | awk '{print $2}')

i=1
ext=$(echo "$image" | sed -e 's/^.*\.//')
for box in $bboxes; do
    out=$(basename "$image" .$ext)-$(printf "%03d" $i).$ext
    echo "$i $box"
    magick "$image" -crop "$box" +repage "$out"
    ((i++))
done
