"""
Image rules: metadata-only checks of photos before PUSH and folder replace.

- ``defaults``  the built-in rules and their default values
- ``engine``    pure functions: tags + rules -> results
- ``metadata``  tags of photos on a worker (or an uploaded file), via ExifTool
- ``store``     versioned configuration, seen tags and validation runs

Pixel data is never read or decoded, anywhere.
"""
